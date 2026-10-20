"""원본 지역명을 베를린 12개 구(Bezirk)로 정규화한다.

사이트마다 구 이름, 2001년 이전 옛 구 이름, 동네(Ortsteil) 이름을 섞어 쓰므로
알려진 이름만 매핑하고, 모르는 이름은 None 으로 남겨 원본(district_raw)을 보존한다.
"""

BEZIRKE = (
    "Mitte",
    "Friedrichshain-Kreuzberg",
    "Pankow",
    "Charlottenburg-Wilmersdorf",
    "Spandau",
    "Steglitz-Zehlendorf",
    "Tempelhof-Schöneberg",
    "Neukölln",
    "Treptow-Köpenick",
    "Marzahn-Hellersdorf",
    "Lichtenberg",
    "Reinickendorf",
)

_ALIASES = {
    "Mitte": ["Moabit", "Wedding", "Gesundbrunnen", "Tiergarten", "Hansaviertel"],
    "Friedrichshain-Kreuzberg": ["Friedrichshain", "Kreuzberg"],
    "Pankow": [
        "Prenzlauer Berg", "Weißensee", "Heinersdorf", "Französisch Buchholz",
        "Niederschönhausen", "Buch", "Karow", "Blankenburg", "Rosenthal",
        "Wilhelmsruh", "Blankenfelde", "Stadtrandsiedlung Malchow",
    ],
    "Charlottenburg-Wilmersdorf": [
        "Charlottenburg", "Wilmersdorf", "Charlottenburg-Nord", "Westend",
        "Halensee", "Grunewald", "Schmargendorf",
    ],
    "Spandau": [
        "Staaken", "Siemensstadt", "Haselhorst", "Wilhelmstadt", "Gatow",
        "Kladow", "Hakenfelde", "Falkenhagener Feld",
    ],
    "Steglitz-Zehlendorf": [
        "Steglitz", "Zehlendorf", "Lichterfelde", "Lankwitz", "Dahlem",
        "Nikolassee", "Wannsee",
    ],
    "Tempelhof-Schöneberg": [
        "Tempelhof", "Schöneberg", "Friedenau", "Mariendorf", "Marienfelde",
        "Lichtenrade",
    ],
    "Neukölln": ["Britz", "Buckow", "Rudow", "Gropiusstadt"],
    "Treptow-Köpenick": [
        "Treptow", "Köpenick", "Alt-Treptow", "Plänterwald", "Baumschulenweg",
        "Johannisthal", "Niederschöneweide", "Oberschöneweide", "Adlershof",
        "Altglienicke", "Bohnsdorf", "Grünau", "Friedrichshagen", "Rahnsdorf",
        "Müggelheim", "Schmöckwitz",
    ],
    "Marzahn-Hellersdorf": [
        "Marzahn", "Hellersdorf", "Biesdorf", "Kaulsdorf", "Mahlsdorf",
    ],
    "Lichtenberg": [
        "Hohenschönhausen", "Alt-Hohenschönhausen", "Neu-Hohenschönhausen",
        "Friedrichsfelde", "Karlshorst", "Rummelsburg", "Fennpfuhl",
        "Falkenberg", "Malchow", "Wartenberg",
    ],
    "Reinickendorf": [
        "Tegel", "Wittenau", "Hermsdorf", "Frohnau", "Heiligensee",
        "Konradshöhe", "Lübars", "Waidmannslust", "Märkisches Viertel",
        "Borsigwalde",
    ],
}


def _key(name):
    return " ".join(name.replace("–", "-").replace("—", "-").split()).casefold()


_LOOKUP = {_key(b): b for b in BEZIRKE}
for _bezirk, _names in _ALIASES.items():
    for _name in _names:
        _LOOKUP[_key(_name)] = _bezirk


def normalize_district(raw):
    """원본 지역명을 Bezirk 이름으로 바꾼다. 매핑할 수 없으면 None."""
    if not raw or not raw.strip():
        return None
    key = _key(raw)
    if key.startswith("berlin-"):
        key = key[len("berlin-"):]
    return _LOOKUP.get(key)
