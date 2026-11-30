"""Catalog labels and the stable families owners can use in rules."""

FAMILIES = {
    'pop': ('pop', 'k-pop', 'j-pop'),
    'rock': ('rock', 'metal', 'hard rock'),
    'alternative': ('alternative', 'indie rock', 'indie pop'),
    'hip-hop': ('hip-hop', 'hip-hop/rap', 'rap'),
    'r&b': ('r&b', 'r&b/soul', 'soul'),
    'electronic': ('electronic', 'dance', 'house', 'techno', 'edm'),
    'country': ('country',),
    'latin': ('latin', 'latin pop', 'reggaeton'),
    'jazz': ('jazz',),
    'classical': ('classical',),
    'children': ("children's music", 'children'),
    'karaoke': ('karaoke',),
    'soundtrack': ('soundtrack',),
    'world': ('world',),
    'other': ('other',),
}
_BY_LABEL = {label: family for family, labels in FAMILIES.items() for label in labels}


def genre_family(label):
    return _BY_LABEL.get(label.strip().casefold(), 'other') if label else None
