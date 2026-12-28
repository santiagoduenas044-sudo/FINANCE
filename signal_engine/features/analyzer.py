"""MarketAnalyzer: the Market Analysis facade.

Given an as-of view of bars (a TimeframeView from AnalysisContext) it computes
the indicator set and the market-structure objects, returning a single
``TimeframeAnalysis`` domain object for the Setup Engine to consume later.

This layer contains NO strategy, NO signals, NO risk, NO IA. It only produces
reliable, no-lookahead analysis tools.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from functools import cached_property

import pandas as pd

from ..data.context import AnalysisContext, TimeframeView
from . import indicators as ind
from .market_structure import MarketStructureProvider, get_structure_provider
from .market_structure.models import (
    FairValueGap, LiquidityLevel, OrderBlock, StructureEvent, SwingPoint,
)


@dataclass(frozen=True)
class TimeframeAnalysis:
    timeframe: str
    decision_time: pd.Timestamp
    indicators: pd.DataFrame            # aligned to the view's bars
    swings: list[SwingPoint]
    structure_events: list[StructureEvent]
    fair_value_gaps: list[FairValueGap]
    liquidity_levels: list[LiquidityLevel]
    order_blocks: list[OrderBlock] = field(default_factory=list)


class LazyTimeframeAnalysis:
    """A TimeframeAnalysis whose parts are worked out when they are read. The
    zone strategies only read the swings, and the rest (structure breaks,
    order blocks, liquidity, indicators) took most of a backtest."""

    def __init__(self, timeframe: str, decision_time: pd.Timestamp, bars: pd.DataFrame,
                 provider: MarketStructureProvider, with_order_blocks: bool):
        self.timeframe, self.decision_time = timeframe, decision_time
        self._bars, self._provider, self._with = bars, provider, with_order_blocks

    @cached_property
    def indicators(self) -> pd.DataFrame:
        return ind.compute_indicators(self._bars)

    @cached_property
    def swings(self) -> list[SwingPoint]:
        return self._provider.swings(self._bars)

    @cached_property
    def structure_events(self) -> list[StructureEvent]:
        return self._provider.structure_events(self._bars)

    @cached_property
    def fair_value_gaps(self) -> list[FairValueGap]:
        return self._provider.fair_value_gaps(self._bars)

    @cached_property
    def liquidity_levels(self) -> list[LiquidityLevel]:
        return self._provider.liquidity_levels(self._bars)

    @cached_property
    def order_blocks(self) -> list[OrderBlock]:
        return self._provider.order_blocks(self._bars) if self._with else []


@dataclass(frozen=True)
class MarketAnalysis:
    symbol: str
    decision_time: pd.Timestamp
    by_timeframe: dict[str, TimeframeAnalysis]


class LazyAnalysis:
    """Stands in for a MarketAnalysis and computes it on first use. A detector
    that decides from the bars alone (zone_retrace, most bars) never pays for
    the full structure scan; one that reads `.by_timeframe` gets the same
    result it always did."""

    def __init__(self, analyzer: "MarketAnalyzer", ctx: AnalysisContext):
        self._analyzer, self._ctx, self._value = analyzer, ctx, None

    @property
    def computed(self) -> bool:
        return self._value is not None

    def __getattr__(self, name):
        if self._value is None:
            self._value = self._analyzer.analyze(self._ctx)
        return getattr(self._value, name)


class MarketAnalyzer:
    def __init__(self, provider: MarketStructureProvider | None = None,
                 backend: str = "native", provider_kwargs: dict | None = None,
                 with_order_blocks: bool = True, max_bars: int | None = None):
        self.provider = provider or get_structure_provider(backend, **(provider_kwargs or {}))
        self.with_order_blocks = with_order_blocks
        self.max_bars = max_bars
        self._last: tuple | None = None   # (key, MarketAnalysis) of the last call

    def analyze_view(self, view: TimeframeView,
                     decision_time: pd.Timestamp) -> TimeframeAnalysis:
        bars = view.bars
        if self.max_bars and len(bars) > self.max_bars:
            bars = bars.iloc[-self.max_bars:]
        return LazyTimeframeAnalysis(view.timeframe, decision_time, bars, self.provider, self.with_order_blocks)

    def analyze(self, ctx: AnalysisContext) -> MarketAnalysis:
        # The runtime analyses the same context twice per cycle (setups, then
        # GHOST); the result is a pure function of the context, so reuse it.
        key = id(ctx)
        if self._last is not None and self._last[0] == key and self._last[1] is ctx:
            return self._last[2]
        views = {
            ctx.htf.timeframe: ctx.htf,
            ctx.structure.timeframe: ctx.structure,
            ctx.execution.timeframe: ctx.execution,
        }
        by_tf = {tf: self.analyze_view(v, ctx.decision_time) for tf, v in views.items()}
        result = MarketAnalysis(ctx.symbol, ctx.decision_time, by_tf)
        self._last = (key, ctx, result)
        return result
