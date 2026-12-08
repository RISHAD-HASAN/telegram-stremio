"""Telling a Matroska file from a WebM one by its EBML header.

A split upload that is really a video is announced as video instead of as an
archive part, so the content type has to be read out of the first bytes. The
header also comes from the network, so nothing here may raise on junk.
"""

import pytest

from Backend.helper.stream_container import split_video_content_type

EBML = b"\x1a\x45\xdf\xa3"


def vint(value, *, size=True, length=1):
    """One EBML variable-size integer, the way a real file stores it."""
    if size:
        return ((1 << (7 * length)) | value).to_bytes(length, "big")
    return value.to_bytes(length, "big")


def element(tag, payload, *, tag_length=2, size_length=1):
    return vint(tag, size=False, length=tag_length) + vint(len(payload), length=size_length) + payload


def header(doc_type, *, extra=b"", padding=0):
    body = element(0x4282, doc_type)                      # DocType
    body += element(0x4287, b"\x04")                      # DocTypeVersion
    body += extra
    if padding:
        body += element(0xEC, b"\x00" * padding)          # Void, fills out the header
    return EBML + vint(len(body), length=1) + body


def test_matroska_is_recognised():
    assert split_video_content_type(header(b"matroska")) == "video/x-matroska"


def test_webm_is_recognised():
    assert split_video_content_type(header(b"webm")) == "video/webm"


def test_other_elements_before_the_doc_type_are_skipped():
    body = element(0x4286, b"\x01") + element(0x4282, b"webm")
    prefix = EBML + vint(len(body), length=1) + body
    assert split_video_content_type(prefix) == "video/webm"


def test_a_real_mkv_file_header_is_read():
    """The bytes ffmpeg writes at the start of an mkv."""
    prefix = (
        EBML + b"\x9f"                       # header, size 31
        + b"\x42\x86\x81\x01"                # EBMLVersion 1
        + b"\x42\xf7\x81\x01"                # EBMLReadVersion 1
        + b"\x42\xf2\x81\x04"                # EBMLMaxIDLength 4
        + b"\x42\xf3\x81\x08"                # EBMLMaxSizeLength 8
        + b"\x42\x82\x88matroska"            # DocType
        + b"\x42\x87\x81\x04"                # DocTypeVersion 4
        + b"\x42\x85\x81\x02"                # DocTypeReadVersion 2
    )
    assert split_video_content_type(prefix) == "video/x-matroska"


def test_a_real_webm_header_is_read():
    prefix = (
        EBML + b"\x9f"
        + b"\x42\x86\x81\x01"
        + b"\x42\xf7\x81\x01"
        + b"\x42\xf2\x81\x04"
        + b"\x42\xf3\x81\x08"
        + b"\x42\x82\x84webm"
        + b"\x42\x87\x81\x04"
        + b"\x42\x85\x81\x02"
    )
    assert split_video_content_type(prefix) == "video/webm"


def test_an_unknown_doc_type_is_not_guessed():
    assert split_video_content_type(header(b"ogg")) is None
    assert split_video_content_type(header(b"")) is None


def test_a_header_without_a_doc_type_is_not_guessed():
    body = element(0x4286, b"\x01")
    assert split_video_content_type(EBML + vint(len(body), length=1) + body) is None


def test_an_incomplete_header_is_not_guessed():
    complete = header(b"matroska")
    # every truncation must answer None, not a wrong type and not an exception
    for length in range(len(complete)):
        assert split_video_content_type(complete[:length]) is None


def test_a_truncated_tail_inside_a_later_element_is_not_guessed():
    complete = header(b"matroska", padding=64)
    assert split_video_content_type(complete) == "video/x-matroska"
    for length in range(len(EBML), len(complete) - 1):
        assert split_video_content_type(complete[:length]) is None


@pytest.mark.parametrize("prefix", [
    b"",
    b"\x00",
    b"not a video at all",
    b"PK\x03\x04",                      # a zip
    b"\x00\x00\x00\x18ftypmp42",        # an mp4
    b"\x1a",                            # the start of the EBML id only
    b"\x1a\x45\xdf\xa3",                # the EBML id and nothing else
])
def test_anything_that_is_not_an_ebml_header_is_none(prefix):
    assert split_video_content_type(prefix) is None


def test_a_header_claiming_more_bytes_than_it_has_is_refused():
    prefix = EBML + b"\x40" + b"\x00" * 8      # size 2^56, no elements behind it
    assert split_video_content_type(prefix) is None


def test_a_size_that_points_past_the_buffer_is_refused():
    body = element(0x4282, b"matroska")
    prefix = EBML + vint(len(body), length=1) + body[:-3]
    assert split_video_content_type(prefix) is None


def test_a_zero_byte_element_id_is_not_read_as_a_tag():
    prefix = EBML + vint(4, length=1) + b"\x00\x00\x00\x00"
    assert split_video_content_type(prefix) is None


def test_an_unknown_size_marker_is_refused():
    # 0xff is the reserved "unknown size" marker
    prefix = EBML + b"\xff" + element(0x4282, b"matroska")
    assert split_video_content_type(prefix) is None


def test_a_five_byte_element_id_is_not_a_tag():
    prefix = EBML + vint(12, length=1) + b"\x08\x00\x00\x00\x00" + b"\x84" + b"webm"
    assert split_video_content_type(prefix) is None


def test_junk_never_raises():
    junk = bytes(range(256)) * 4
    for start in range(0, 64):
        split_video_content_type(junk[start:start + 96])
