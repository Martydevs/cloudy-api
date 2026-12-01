import unicodedata

import pytest

from cloudy_api.services.letras import (
    LetrasPageError,
    LetrasUrlError,
    SongUrl,
    lyrics_text,
    normalize_line,
    parse_song_page,
    parse_song_url,
)
from cloudy_api.services.lyrics_parser import MAX_LINES

# Synthetic page shaped like the Letras fixtures the Nuxt app recorded: page
# chrome, the original lyrics, a translation and unrelated blocks.
SONG_PAGE = """
<!DOCTYPE html>
<html><head>
<title>CANCIÓN DE PRUEBA - Artista Inventado - LETRAS.COM</title>
<script>window.ads = "should not appear";</script><style>.x { color: red }</style>
</head><body>
  <nav><p>Menú del sitio</p></nav>
  <h1 class="head-title">Canción de prueba</h1>
  <a class="title-secondary" href="/artista-inventado/"><h2>Artista  Inventado</h2></a>
  <div class="lyric-original">
    <p>Primera línea<br>
       segunda&nbsp;línea<br/>
       tercera <a href="/x">línea</a> con <b>énfasis</b></p>
    <!-- an ad slot -->
    <p>¡Coro, coro!<br>¿Otra vez?</p>
    <p>¡Coro, coro!<br>¿Otra vez?</p>
  </div>
  <div class="lyric-translation"><p>First line<br>second line</p></div>
  <div class="other"><p>Canciones relacionadas</p></div>
</body></html>
"""


# ---------------------------------------------------------------- song links


@pytest.mark.parametrize(
    ("text", "url", "canonical"),
    [
        (
            "https://www.letras.com/artista/cancion/",
            "https://www.letras.com/artista/cancion/",
            "https://letras.com/artista/cancion",
        ),
        (
            "https://letras.com/artista/cancion",
            "https://letras.com/artista/cancion",
            "https://letras.com/artista/cancion",
        ),
        # Case, default port, query, fragment, repeated slashes and outer spaces.
        (
            "  HTTPS://WWW.Letras.COM:443//Artista-1//Mi-Cancion/?utm=x#letra  ",
            "https://www.letras.com/artista-1/mi-cancion/",
            "https://letras.com/artista-1/mi-cancion",
        ),
    ],
)
def test_accepts_letras_song_links(text: str, url: str, canonical: str) -> None:
    song = parse_song_url(text)
    assert song.url == url
    assert song.canonical == canonical


def test_song_url_is_rebuilt_from_validated_parts() -> None:
    song = parse_song_url("https://letras.com/a-b/c-d/")
    assert song == SongUrl(host="letras.com", artist="a-b", slug="c-d", trailing_slash=True)
    assert song.path == "/a-b/c-d/"


@pytest.mark.parametrize(
    ("text", "code"),
    [
        # Not a URL at all.
        ("", "invalid_url"),
        ("   ", "invalid_url"),
        ("not a url", "invalid_url"),
        ("www.letras.com/artista/cancion/", "invalid_url"),
        ("https://", "invalid_url"),
        ("https://[letras.com/artista/cancion", "invalid_url"),
        ("https://letras.com/artista/can cion", "invalid_url"),
        ("https://letras.com/artista/can\ncion", "invalid_url"),
        ("https://letras.com/artista/can\x00cion", "invalid_url"),
        ("https://letras.com/artista/can\tcion", "invalid_url"),
        ("https://letras.com/" + "a" * 2048, "invalid_url"),
        # A Letras page, but not a song.
        ("https://letras.com/", "invalid_url"),
        ("https://letras.com/artista/", "invalid_url"),
        ("https://letras.com/artista/cancion/traduccion.html", "invalid_url"),
        ("https://letras.com/artista/canci%C3%B3n", "invalid_url"),
        ("https://letras.com/artista/canción", "invalid_url"),
        ("https://letras.com/../etc/passwd", "invalid_url"),
        # Unsafe scheme, port or credentials.
        ("http://letras.com/artista/cancion", "disallowed_destination"),
        ("ftp://letras.com/artista/cancion", "disallowed_destination"),
        ("file://letras.com/artista/cancion", "disallowed_destination"),
        ("https://letras.com:8443/artista/cancion", "disallowed_destination"),
        ("https://letras.com:80/artista/cancion", "disallowed_destination"),
        ("https://letras.com:99999/artista/cancion", "disallowed_destination"),
        ("https://letras.com:abc/artista/cancion", "disallowed_destination"),
        ("https://user@letras.com/artista/cancion", "disallowed_destination"),
        ("https://user:pass@letras.com/artista/cancion", "disallowed_destination"),
        ("https://@letras.com/artista/cancion", "disallowed_destination"),
        # Another host, however much it looks like Letras.
        ("https://example.com/artista/cancion", "unsupported_provider"),
        ("https://evil-letras.com/artista/cancion", "unsupported_provider"),
        ("https://letras.com.evil.test/artista/cancion", "unsupported_provider"),
        ("https://m.letras.com/artista/cancion", "unsupported_provider"),
        ("https://letras.com./artista/cancion", "unsupported_provider"),
        ("https://letras.com@evil.test/artista/cancion", "unsupported_provider"),
        ("https://letras.com\\@evil.test/artista/cancion", "unsupported_provider"),
        ("https://lеtras.com/artista/cancion", "unsupported_provider"),  # Cyrillic «е»
        ("https://xn--ltras-9ua.com/artista/cancion", "unsupported_provider"),
        ("https://127.0.0.1/artista/cancion", "unsupported_provider"),
        ("https://10.0.0.5/artista/cancion", "unsupported_provider"),
        ("https://169.254.169.254/latest/meta-data", "unsupported_provider"),
        ("https://[::1]/artista/cancion", "unsupported_provider"),
        ("https://[::ffff:127.0.0.1]/artista/cancion", "unsupported_provider"),
        ("https://localhost/artista/cancion", "unsupported_provider"),
    ],
)
def test_rejects_everything_else(text: str, code: str) -> None:
    with pytest.raises(LetrasUrlError) as excinfo:
        parse_song_url(text)
    assert excinfo.value.code == code


# ---------------------------------------------------------------- song page


def test_reads_original_lyrics_title_and_artist() -> None:
    song = parse_song_page(SONG_PAGE)
    assert song.title == "Canción de prueba"
    assert song.artist == "Artista Inventado"
    assert song.stanzas == [
        ["Primera línea", "segunda línea", "tercera línea con énfasis"],
        ["¡Coro, coro!", "¿Otra vez?"],
        ["¡Coro, coro!", "¿Otra vez?"],  # a repeated chorus stays repeated
    ]


def test_leaves_out_translation_chrome_scripts_and_comments() -> None:
    text = lyrics_text(parse_song_page(SONG_PAGE).stanzas)
    for unwanted in ("First line", "Menú", "relacionadas", "ads", "color", "ad slot"):
        assert unwanted not in text


def test_original_lyrics_win_even_when_the_translation_comes_first() -> None:
    html = """
    <div class="lyric-translation"><p>Translated</p></div>
    <div class="lyric lyric-original"><p>Original</p></div>
    """
    assert parse_song_page(html).stanzas == [["Original"]]


def test_source_newlines_and_indentation_are_not_line_breaks() -> None:
    html = '<div class="lyric-original"><p>\r\n   Una\r\n   sola\tlínea <br>\r\n   Otra\r\n</p></div>'
    assert parse_song_page(html).stanzas == [["Una sola línea", "Otra"]]


def test_inline_markup_stays_on_the_same_line() -> None:
    html = '<div class="lyric-original"><p>Can<b>ta</b>ré <span><i>siempre</i></span>, sí</p></div>'
    assert parse_song_page(html).stanzas == [["Cantaré siempre, sí"]]


def test_entities_are_decoded_once() -> None:
    html = '<div class="lyric-original"><p>T&uacute; &amp; yo<br>&amp;lt;3 &#241;and&#xFA;</p></div>'
    assert parse_song_page(html).stanzas == [["Tú & yo", "&lt;3 ñandú"]]


def test_without_paragraphs_a_blank_line_separates_stanzas() -> None:
    html = '<div class="lyric-original">Uno<br>Dos<br><br><br>Tres<br></div>'
    assert parse_song_page(html).stanzas == [["Uno", "Dos"], ["Tres"]]


def test_text_outside_paragraphs_is_kept_in_order() -> None:
    html = '<div class="lyric-original">Intro<p>Uno<br>Dos</p>Puente<br>hablado<p>Tres</p>Final</div>'
    assert parse_song_page(html).stanzas == [
        ["Intro"],
        ["Uno", "Dos"],
        ["Puente", "hablado"],
        ["Tres"],
        ["Final"],
    ]


def test_empty_paragraphs_and_lines_are_dropped() -> None:
    html = '<div class="lyric-original"><p></p><p> <br>&nbsp;<br>Uno<br> </p><p><br></p></div>'
    assert parse_song_page(html).stanzas == [["Uno"]]


def test_reads_bytes_with_the_declared_encoding() -> None:
    html = '<div class="lyric-original"><p>Corazón español</p></div>'.encode("latin-1")
    assert parse_song_page(html, "latin-1").stanzas == [["Corazón español"]]


def test_reads_utf8_bytes_without_a_declared_encoding() -> None:
    html = '<div class="lyric-original"><p>Corazón español</p></div>'.encode()
    assert parse_song_page(html).stanzas == [["Corazón español"]]


@pytest.mark.parametrize(
    "html",
    [
        "",
        "<html><body><h1>Verifying you are human</h1><p>Please wait…</p></body></html>",
        # Lyrics-looking text outside the container is not lyrics: no fallback.
        "<h1>Canción</h1><div class='cnt-letra'><p>Uno<br>Dos</p></div>",
        '<div class="lyric-original"></div>',
        '<div class="lyric-original"><p> <br> </p><script>var a = "x";</script></div>',
        '<div class="lyric-original"><!-- nothing here --></div>',
    ],
)
def test_no_container_or_no_lines_means_no_lyrics(html: str) -> None:
    with pytest.raises(LetrasPageError) as excinfo:
        parse_song_page(html)
    assert excinfo.value.code == "lyrics_not_found"


def test_malformed_markup_still_reads_what_is_there() -> None:
    html = '<h1>Rota<div class="lyric-original"><p>Uno<br>Dos<p>Tres'
    song = parse_song_page(html)
    # The unclosed <p> nests the next one; each line is still read exactly once.
    assert song.stanzas == [["Uno", "Dos"], ["Tres"]]


def test_more_than_the_line_limit_is_too_long() -> None:
    def page(lines: int) -> str:
        return f'<div class="lyric-original"><p>{"<br>".join(["la"] * lines)}</p></div>'

    assert len(parse_song_page(page(MAX_LINES)).stanzas[0]) == MAX_LINES
    with pytest.raises(LetrasPageError) as excinfo:
        parse_song_page(page(MAX_LINES + 1))
    assert excinfo.value.code == "lyrics_too_long"


# ---------------------------------------------------------------- metadata


def lyrics_page(head: str = "", body: str = "") -> str:
    return f'<html><head>{head}</head><body>{body}<div class="lyric-original"><p>La</p></div></body></html>'


def test_title_and_artist_fall_back_to_the_page_title() -> None:
    song = parse_song_page(lyrics_page("<title>MI CANCIÓN - Mi Artista - LETRAS.COM</title>"))
    assert (song.title, song.artist) == ("MI CANCIÓN", "Mi Artista")


def test_page_title_with_only_a_song_name_gives_no_artist() -> None:
    song = parse_song_page(lyrics_page("<title>Mi canción - Letras.com</title>"))
    assert (song.title, song.artist) == ("Mi canción", None)


@pytest.mark.parametrize(
    "head",
    [
        "",
        "<title></title>",
        "<title>Just a moment...</title>",
        "<title>Algo - Otra cosa</title>",  # not the site's pattern: not trusted
    ],
)
def test_metadata_is_null_rather_than_invented(head: str) -> None:
    song = parse_song_page(lyrics_page(head))
    assert (song.title, song.artist) == (None, None)


def test_heading_and_artist_link_win_over_the_page_title() -> None:
    song = parse_song_page(
        lyrics_page(
            "<title>OTRO - Otro Artista - LETRAS.COM</title>",
            '<h1>El  título\n real</h1><h2 class="title-secondary">La Banda</h2>',
        )
    )
    assert (song.title, song.artist) == ("El título real", "La Banda")


def test_empty_heading_falls_back_and_long_metadata_is_cut() -> None:
    song = parse_song_page(
        lyrics_page(
            f"<title>{'t' * 250} - {'a' * 250} - LETRAS.COM</title>",
            '<h1> </h1><a class="title-secondary"></a>',
        )
    )
    assert song.title == "t" * 200
    assert song.artist == "a" * 200


def test_svg_titles_are_not_the_page_title() -> None:
    song = parse_song_page(lyrics_page(body="<svg><title>Icono - LETRAS.COM</title></svg>"))
    assert song.title is None


# ---------------------------------------------------------------- normalization


def test_normalize_line_composes_accents_and_tidies_spaces() -> None:
    decomposed = "Cancio\u0301n\u00a0 de\tcuna "
    line = normalize_line(decomposed)
    assert line == "Canción de cuna"
    assert unicodedata.is_normalized("NFC", line)


def test_normalize_line_keeps_case_punctuation_and_symbols() -> None:
    text = "¡Ay, AMOR… (x2) — «ñandú» & ½ 🎵!"
    assert normalize_line(text) == text


def test_decomposed_page_text_comes_out_composed() -> None:
    html = '<div class="lyric-original"><p>Corazo\u0301n</p></div>'
    assert parse_song_page(html).stanzas == [["Corazón"]]


def test_lyrics_text_joins_lines_and_stanzas() -> None:
    stanzas = [["Uno", "Dos"], ["Tres"], ["Uno", "Dos"]]
    assert lyrics_text(stanzas) == "Uno\nDos\n\nTres\n\nUno\nDos"
    assert [block.split("\n") for block in lyrics_text(stanzas).split("\n\n")] == stanzas
