import base64
import binascii

import pytest

from aes import decrypt, encrypt

ASCII_URL = 'https://example.com/search?q=hello&lang=en'
CHINESE_URL = 'https://例子.测试/搜索?关键词=中文'

RAISES = (ValueError, AssertionError, binascii.Error,
          UnicodeDecodeError, IndexError)


@pytest.mark.parametrize('text', [ASCII_URL, CHINESE_URL])
def test_encrypt_decrypt_round_trip(text):
    cipher = encrypt(text)
    assert cipher != text
    assert decrypt(cipher) == text


@pytest.mark.parametrize('bad', [
    'not-base64!!!',                              # invalid base64
    base64.b64encode(b'garbage').decode(),        # missing 'Salted__' magic
    base64.b64encode(b'Salted__').decode(),       # truncated salt
])
def test_invalid_ciphertext_raises(bad):
    with pytest.raises(RAISES):
        decrypt(bad)


def test_tampered_ciphertext_raises():
    cipher = encrypt(ASCII_URL)
    # Flipping the first base64 character breaks the "Salted__" magic header.
    tampered = ('V' if cipher[0] != 'V' else 'W') + cipher[1:]
    with pytest.raises(RAISES):
        decrypt(tampered)
