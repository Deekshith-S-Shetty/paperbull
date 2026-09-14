from paperbull.accounts.passwords import DUMMY_HASH, hash_password, needs_rehash, verify_password


def test_hash_is_argon2id_and_verifies() -> None:
    h = hash_password("correct horse battery")
    assert h.startswith("$argon2id$")
    assert verify_password(h, "correct horse battery")
    assert not verify_password(h, "wrong password!!")


def test_verify_tolerates_garbage_hash() -> None:
    assert not verify_password("not-a-hash", "anything")


def test_fresh_hash_does_not_need_rehash() -> None:
    assert not needs_rehash(hash_password("another password"))


def test_dummy_hash_is_valid_argon2() -> None:
    assert DUMMY_HASH.startswith("$argon2id$")
