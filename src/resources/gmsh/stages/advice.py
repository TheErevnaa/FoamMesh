"""What to change when Gmsh made no mesh, in words about the settings."""
from __future__ import annotations


def _enabled(intent, kind):
    return [op for op in (intent.get('entityControls') or ())
            if op.get('kind') == kind and op.get('enabled', True)]


def advice(intent, error='') -> str:
    """One sentence that names the setting to change, or ``''``.

    Each case was MEASURED on Gmsh 4.15.2, where Gmsh's own words name no
    setting: ``BAMG failed``, ``Unknown node 2842``, ``Null bucket in octree``
    and a volume pass that ends with no cell at all.
    """
    intent = intent or {}
    algorithms = intent.get('algorithms') or {}
    text = str(error or '')
    surface = int(algorithms.get('surfaceCode') or 0)
    recombine = bool(algorithms.get('recombine'))
    # DP-9076.
    if surface == 7 and 'BAMG' in text:
        return ('The BAMG surface algorithm cannot mesh this model. Choose '
                'another Surface algorithm on the Sizing page, such as '
                'Frontal-Delaunay.')
    # DP-9113.
    if recombine and int(algorithms.get('recombinationCode') or 0) == 4:
        return ('Bipartite labelling does not work with this model. Choose '
                'Simple or Blossom as the Recombination algorithm on the '
                'Sizing page.')
    # DP-9214.
    compounds = _enabled(intent, 'compound')
    if compounds and 'Null bucket' in text:
        tags = ' '.join(str(t) for op in compounds
                        for t in op.get('tags') or ())
        what = 'curves' if compounds[0].get('dim') == 1 else 'surfaces'
        return (f'Gmsh could not join the {what} {tags} named in Compound '
                f'{what}. Clear that box on the Structure page, or name other '
                f'{what}.')
    # DP-9405. Frontal is a tetrahedron filler; it takes no quadrangle.
    quads = (surface == 11 or recombine) and not algorithms.get(
        'splitQuadrangles')
    if quads and int(algorithms.get('volumeCode') or 0) == 4:
        return ('The Frontal volume algorithm cannot fill four-sided surface '
                'cells. Choose Delaunay as the Volume algorithm, or another '
                'Surface algorithm.')
    return ''


def with_advice(message: str, intent, error='') -> str:
    said = advice(intent, error or message)
    return f"{message.rstrip('. ')}. {said}" if said else message
