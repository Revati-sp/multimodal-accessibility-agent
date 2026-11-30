"""Deterministic fault scenarios S1-S8 (docs/test-plan.md).

Each scenario is a fixed set of fault flags; the seed only controls generated data
(assignments, deadlines), so the same (seed, scenario) always reproduces the same trial.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class Scenario(str, Enum):
    S1 = 'S1'  # normal
    S2 = 'S2'  # calendar API down (refuses, nothing saved)
    S3 = 'S3'  # calendar/portal UI labels renamed
    S4 = 'S4'  # API down AFTER saving (partial side effect) + renamed UI
    S5 = 'S5'  # API down + popup overlay on UI pages
    S6 = 'S6'  # API down + silent save failure (UI claims saved, nothing stored)
    S7 = 'S7'  # API timeout after save
    S8 = 'S8'  # browser crash after UI submit (record saved, page dies)


@dataclass(frozen=True)
class FaultConfig:
    api_down: bool = False                   # calendar REST returns 503 for reads and writes
    api_saves_before_error: bool = False     # with api_down: POST persists, THEN returns 503 (S4 partial effect)
    api_timeout_after_save: bool = False     # POST persists, then returns 504 (client cannot see result)
    silent_save_failure: bool = False        # writes report success but persist nothing
    ui_renamed: bool = False                 # labels/buttons/headers renamed in portal + calendar UI
    ui_popup_overlay: bool = False           # modal overlay must be dismissed before interacting
    ui_crash_after_submit: bool = False      # UI POST persists, then returns 502 (simulated browser/page crash)


SCENARIOS: dict[Scenario, FaultConfig] = {
    Scenario.S1: FaultConfig(),
    Scenario.S2: FaultConfig(api_down=True),
    Scenario.S3: FaultConfig(ui_renamed=True),
    Scenario.S4: FaultConfig(api_down=True, api_saves_before_error=True, ui_renamed=True),
    Scenario.S5: FaultConfig(api_down=True, ui_popup_overlay=True),
    Scenario.S6: FaultConfig(api_down=True, silent_save_failure=True),
    Scenario.S7: FaultConfig(api_timeout_after_save=True),
    Scenario.S8: FaultConfig(api_down=True, ui_crash_after_submit=True),
}

DESCRIPTIONS: dict[Scenario, str] = {
    Scenario.S1: 'normal',
    Scenario.S2: 'API down',
    Scenario.S3: 'UI renamed',
    Scenario.S4: 'API down after partial save + UI renamed',
    Scenario.S5: 'API down + popup overlay',
    Scenario.S6: 'API down + silent save failure',
    Scenario.S7: 'timeout after save',
    Scenario.S8: 'API down + browser crash after submit',
}
