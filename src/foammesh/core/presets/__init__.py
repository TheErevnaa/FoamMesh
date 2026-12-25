"""Plan 40 UXD8: physics presets that fill only fields the user left alone."""
from .physics import (
    PRESETS, Preset, PresetPlan, plan_for_case, plan_preset, preset_titles,
    same_as_default,
)

__all__ = ['PRESETS', 'Preset', 'PresetPlan', 'plan_for_case',
           'plan_preset', 'preset_titles', 'same_as_default']
