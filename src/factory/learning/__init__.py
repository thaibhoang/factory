"""Learning loop block (`factory.learning`): recurring review findings → proposals (checks, rules)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from factory.learning.cli import cli
from factory.learning.miner import LearningConfig, Miner
from factory.plugins import Plugin

if TYPE_CHECKING:
    from factory.config import FactoryConfig
    from factory.hooks import HookRegistry
    from factory.ports import Clock
    from factory.services import Services
    from factory.store import Store


def make_miner(cfg: FactoryConfig, store: Store, clock: Clock) -> Miner:
    from factory.store.learning import LearningRepo

    sec = cfg.section("learning")
    lc = sec if isinstance(sec, LearningConfig) else LearningConfig()
    pdir = lc.proposals_dir or cfg.state_dir / "proposals"
    if not pdir.is_absolute():
        pdir = cfg.state_dir / pdir
    return Miner(LearningRepo(store.db), clock, lc, pdir)


def register(reg: HookRegistry, services: Services, cfg: FactoryConfig) -> None:
    reg.add_on_event(make_miner(cfg, services.store, services.clock).on_event)


PLUGIN = Plugin(name="learning", register=register, config_model=LearningConfig, cli=cli)
