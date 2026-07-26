"""SQLCipher acceptance tests using only ephemeral synthetic databases and keys."""

from __future__ import annotations

import logging
import secrets
import sqlite3
from pathlib import Path

import pytest
from sqlcipher3 import dbapi2 as sqlcipher

DATABASE_KEY_BYTES = 32
SQLITE_HEADER = b"SQLite format 3\x00"


def _raw_key_pragma(key: bytes, *, rekey: bool = False) -> str:
    if not isinstance(key, bytes) or len(key) != DATABASE_KEY_BYTES:
        raise ValueError("Synthetic SQLCipher keys must contain exactly 32 bytes.")
    operation = "rekey" if rekey else "key"
    return f"""PRAGMA {operation} = "x'{key.hex()}'" """


def _open_with_key(path: Path, key: bytes) -> sqlcipher.Connection:
    connection = sqlcipher.connect(str(path))
    try:
        connection.execute(_raw_key_pragma(key))
        connection.execute("SELECT count(*) FROM sqlite_master").fetchone()
    except Exception:
        connection.close()
        raise
    return connection


def test_database_is_encrypted_and_rejects_plain_sqlite_and_wrong_key(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    database_path = tmp_path / "synthetic-encrypted.db"
    correct_key = secrets.token_bytes(DATABASE_KEY_BYTES)
    wrong_key = bytes([correct_key[0] ^ 0xFF]) + correct_key[1:]
    plaintext_marker = b"synthetic-plaintext-marker-for-encryption-test"

    with caplog.at_level(logging.DEBUG):
        connection = sqlcipher.connect(str(database_path))
        try:
            connection.execute(_raw_key_pragma(correct_key))
            connection.execute("CREATE TABLE synthetic_records (value BLOB NOT NULL)")
            connection.execute(
                "INSERT INTO synthetic_records (value) VALUES (?)",
                (plaintext_marker,),
            )
            connection.commit()
            assert connection.execute("PRAGMA cipher_version").fetchone()[0]
            plaintext_header = connection.execute("PRAGMA cipher_plaintext_header_size").fetchone()
            assert plaintext_header is not None
            assert int(plaintext_header[0]) == 0
            assert connection.execute("PRAGMA cipher_integrity_check").fetchall() == []
        finally:
            connection.close()

        ciphertext = database_path.read_bytes()
        assert not ciphertext.startswith(SQLITE_HEADER)
        assert plaintext_marker not in ciphertext

        plain_connection = sqlite3.connect(database_path)
        try:
            with pytest.raises(sqlite3.DatabaseError):
                plain_connection.execute("SELECT count(*) FROM sqlite_master").fetchone()
        finally:
            plain_connection.close()

        wrong_connection = sqlcipher.connect(str(database_path))
        try:
            wrong_connection.execute(_raw_key_pragma(wrong_key))
            with pytest.raises(sqlcipher.DatabaseError) as caught:
                wrong_connection.execute("SELECT count(*) FROM sqlite_master").fetchone()
        finally:
            wrong_connection.close()

    captured = capsys.readouterr()
    emitted = "\n".join((caplog.text, captured.out, captured.err, str(caught.value)))
    assert correct_key.hex() not in emitted
    assert wrong_key.hex() not in emitted
    assert repr(correct_key) not in emitted
    assert repr(wrong_key) not in emitted


def test_raw_256_bit_key_can_be_rotated_and_integrity_remains_valid(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    database_path = tmp_path / "synthetic-rekey.db"
    original_key = secrets.token_bytes(DATABASE_KEY_BYTES)
    replacement_key = bytes([original_key[0] ^ 0xFF]) + original_key[1:]
    marker = "synthetic-rotation-marker"

    with caplog.at_level(logging.DEBUG):
        connection = sqlcipher.connect(str(database_path))
        try:
            connection.execute(_raw_key_pragma(original_key))
            connection.execute("CREATE TABLE synthetic_records (value TEXT NOT NULL)")
            connection.execute(
                "INSERT INTO synthetic_records (value) VALUES (?)",
                (marker,),
            )
            connection.commit()
            before_rotation = database_path.read_bytes()

            connection.execute(_raw_key_pragma(replacement_key, rekey=True))
            assert connection.execute("PRAGMA cipher_integrity_check").fetchall() == []
        finally:
            connection.close()

        after_rotation = database_path.read_bytes()
        assert after_rotation != before_rotation

        with pytest.raises(sqlcipher.DatabaseError) as old_key_error:
            old_connection = _open_with_key(database_path, original_key)
            old_connection.close()

        replacement_connection = _open_with_key(database_path, replacement_key)
        try:
            assert replacement_connection.execute(
                "SELECT value FROM synthetic_records"
            ).fetchone() == (marker,)
            assert replacement_connection.execute("PRAGMA cipher_integrity_check").fetchall() == []
        finally:
            replacement_connection.close()

    captured = capsys.readouterr()
    emitted = "\n".join(
        (
            caplog.text,
            captured.out,
            captured.err,
            str(old_key_error.value),
        )
    )
    assert original_key.hex() not in emitted
    assert replacement_key.hex() not in emitted
    assert repr(original_key) not in emitted
    assert repr(replacement_key) not in emitted
