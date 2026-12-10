from __future__ import annotations

import functools
import gc
import json
import os
import random
import sys
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from time import time
from typing import TYPE_CHECKING, cast

import pytest

from pytest_codspeed.config import (
    BenchmarkMarkerOptions,
    CodSpeedConfig,
    PedanticOptions,
)
from pytest_codspeed.instruments import MeasurementMode, get_instrument_from_mode
from pytest_codspeed.telemetry import start_telemetry
from pytest_codspeed.utils import (
    BEFORE_PYTEST_8_1_1,
    HAS_PYTEST_REGISTER_FIXTURE,
    IS_PYTEST_BENCHMARK_INSTALLED,
    IS_PYTEST_SPEED_INSTALLED,
    get_environment_metadata,
    get_git_relative_uri_and_name,
)

from . import __version__
from .comparison import compare_results, find_baseline, print_comparison_report

if TYPE_CHECKING:
    from typing import Any, Callable, ParamSpec, TypeVar

    from pytest_codspeed.instruments import Instrument
    from pytest_codspeed.telemetry import Telemetry

    T = TypeVar("T")
    P = ParamSpec("P")

# Keep these bounds in sync with `requires-python`, the Python classifiers in
# pyproject.toml, and the CI test matrix.
#
# IMPORTANT: Keep in sync with the support matrix on the backend!
MIN_SUPPORTED_PYTHON_VERSION = (3, 9)
MAX_SUPPORTED_PYTHON_VERSION = (3, 15)


def warn_if_unsupported_python_version() -> None:
    version = sys.version_info[:2]
    if MIN_SUPPORTED_PYTHON_VERSION <= version <= MAX_SUPPORTED_PYTHON_VERSION:
        return

    supported = " to ".join(
        f"{major}.{minor}"
        for major, minor in (
            MIN_SUPPORTED_PYTHON_VERSION,
            MAX_SUPPORTED_PYTHON_VERSION,
        )
    )
    warnings.warn(
        f"Python {version[0]}.{version[1]} is not officially supported by "
        f"pytest-codspeed (supported: {supported}). Support is experimental and "
        "untested, measurements may be unreliable.",
        RuntimeWarning,
        stacklevel=2,
    )


@pytest.hookimpl(trylast=True)
def pytest_addoption(parser: pytest.Parser):
    group = parser.getgroup("CodSpeed benchmarking")
    group.addoption(
        "--codspeed",
        action="store_true",
        default=False,
        help="Enable codspeed (not required when using the CodSpeed action)",
    )
    group.addoption(
        "--codspeed-mode",
        action="store",
        choices=[mode.value for mode in MeasurementMode],
        help="The measurement tool to use for measuring performance",
    )
    group.addoption(
        "--codspeed-warmup-time",
        action="store",
        type=float,
        help=(
            "The time to warm up the benchmark for (in seconds), only for walltime mode"
        ),
    )
    group.addoption(
        "--codspeed-max-time",
        action="store",
        type=float,
        help=(
            "The maximum time to run a benchmark for (in seconds), "
            "only for walltime mode"
        ),
    )
    group.addoption(
        "--codspeed-max-rounds",
        action="store",
        type=int,
        help=(
            "The maximum number of rounds to run a benchmark for"
            ", only for walltime mode"
        ),
    )
    group.addoption(
        "--codspeed-capture-output",
        action="store_true",
        default=False,
        help=(
            "Hash the return value of each benchmark and store it in the "
            "result file, enabling correctness checks in local comparisons"
        ),
    )
    group.addoption(
        "--codspeed-eval-report",
        action="store",
        default=None,
        metavar="PATH",
        help=(
            "Write a machine-readable JSON eval report to PATH after comparison. "
            "Requires --codspeed-capture-output and a prior baseline run."
        ),
    )


@dataclass(unsafe_hash=True)
class CodSpeedPlugin:
    is_codspeed_enabled: bool
    mode: MeasurementMode
    instrument: Instrument
    config: CodSpeedConfig
    disabled_plugins: tuple[str, ...]
    profile_folder: Path | None
    benchmark_count: int = field(default=0, hash=False, compare=False)
    telemetry: Telemetry | None = field(default=None, hash=False, compare=False)


PLUGIN_NAME = "codspeed_plugin"


def get_plugin(config: pytest.Config) -> CodSpeedPlugin:
    return cast("CodSpeedPlugin", config.pluginmanager.get_plugin(PLUGIN_NAME))


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config):
    warn_if_unsupported_python_version()
    config.addinivalue_line(
        "markers", "codspeed_benchmark: mark an entire test for codspeed benchmarking"
    )
    config.addinivalue_line(
        "markers", "benchmark: mark an entire test for codspeed benchmarking"
    )
    is_codspeed_enabled = (
        config.getoption("--codspeed") or os.environ.get("CODSPEED_ENV") is not None
    )

    if os.environ.get("CODSPEED_ENV") is not None:
        runner_mode = os.environ.get("CODSPEED_RUNNER_MODE")
        if runner_mode == "walltime":
            default_mode = MeasurementMode.WallTime.value
        elif runner_mode == "memory":
            default_mode = MeasurementMode.Memory.value
        elif runner_mode == "telemetry":
            default_mode = MeasurementMode.Telemetry.value
        else:
            default_mode = MeasurementMode.Simulation.value
    else:
        default_mode = MeasurementMode.WallTime.value

    mode = MeasurementMode(config.getoption("--codspeed-mode", None) or default_mode)
    instrument = get_instrument_from_mode(mode)
    disabled_plugins: list[str] = []
    if is_codspeed_enabled:
        if IS_PYTEST_BENCHMARK_INSTALLED:
            # Disable pytest-benchmark
            object.__setattr__(config.option, "benchmark_disable", True)
            config.pluginmanager.set_blocked("pytest_benchmark")
            config.pluginmanager.set_blocked("pytest-benchmark")
            disabled_plugins.append("pytest-benchmark")
        if IS_PYTEST_SPEED_INSTALLED:
            # Disable pytest-speed
            config.pluginmanager.set_blocked("speed")
            disabled_plugins.append("pytest-speed")

    profile_folder = os.environ.get("CODSPEED_PROFILE_FOLDER")

    codspeed_config = CodSpeedConfig.from_pytest_config(config)

    plugin = CodSpeedPlugin(
        disabled_plugins=tuple(disabled_plugins),
        is_codspeed_enabled=is_codspeed_enabled,
        mode=mode,
        instrument=instrument(codspeed_config, mode),
        config=codspeed_config,
        profile_folder=Path(profile_folder) if profile_folder else None,
    )
    if is_codspeed_enabled and mode == MeasurementMode.Telemetry:
        plugin.telemetry = start_telemetry(service_name=config.rootpath.name)
    config.pluginmanager.register(plugin, PLUGIN_NAME)


@pytest.hookimpl(trylast=True)
def pytest_unconfigure(config: pytest.Config):
    plugin = get_plugin(config)
    if plugin is not None and plugin.telemetry is not None:
        plugin.telemetry.shutdown()
        plugin.telemetry = None


def _benchmark_compat(codspeed_benchmark, request: pytest.FixtureRequest):
    return codspeed_benchmark


@pytest.hookimpl(trylast=True)
def pytest_sessionstart(session: pytest.Session):
    """
    Override the benchmark fixture of pytest-benchmark/pytest-speed after pytest has
    initialized the fixture manager. Use the public API since pytest 9.1, falling
    back to the private fixture mapping on older versions.
    """
    if not (IS_PYTEST_BENCHMARK_INSTALLED or IS_PYTEST_SPEED_INSTALLED):
        return
    codspeed_plugin = session.config.pluginmanager.get_plugin(PLUGIN_NAME)
    if codspeed_plugin is None or not codspeed_plugin.is_codspeed_enabled:
        return

    if HAS_PYTEST_REGISTER_FIXTURE:
        pytest.register_fixture(name="benchmark", func=_benchmark_compat, node=session)
    else:
        fixture_manager = session._fixturemanager
        codspeed_benchmark_fixtures = fixture_manager.getfixturedefs(
            "codspeed_benchmark",
            session.nodeid if BEFORE_PYTEST_8_1_1 else cast("str", session),
        )
        assert codspeed_benchmark_fixtures is not None
        # Archive the alternative benchmark fixture
        fixture_manager._arg2fixturedefs["__benchmark"] = (
            fixture_manager._arg2fixturedefs["benchmark"]
        )
        # Replace the alternative fixture with the codspeed one
        fixture_manager._arg2fixturedefs["benchmark"] = codspeed_benchmark_fixtures


@pytest.hookimpl(trylast=True)
def pytest_report_header(config: pytest.Config):
    plugin = get_plugin(config)
    config_str, warns = plugin.instrument.get_instrument_config_str_and_warns()
    out = [
        (
            f"codspeed: {__version__} ("
            f"{'enabled' if plugin.is_codspeed_enabled else 'disabled'}, {config_str}"
            ")"
        ),
        *warns,
    ]
    if len(plugin.disabled_plugins) > 0:
        out.append(
            "\033[93mCodSpeed had to disable the following plugins: "
            f"{', '.join(plugin.disabled_plugins)}\033[0m"
        )
    return "\n".join(out)


def has_benchmark_fixture(item: pytest.Item) -> bool:
    item_fixtures = getattr(item, "fixturenames", [])
    return "benchmark" in item_fixtures or "codspeed_benchmark" in item_fixtures


def has_benchmark_marker(item: pytest.Item) -> bool:
    return (
        item.get_closest_marker("codspeed_benchmark") is not None
        or item.get_closest_marker("benchmark") is not None
    )


def should_benchmark_item(item: pytest.Item) -> bool:
    return has_benchmark_fixture(item) or has_benchmark_marker(item)


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(
    session: pytest.Session, config: pytest.Config, items: list[pytest.Item]
):
    """Filter out items that should not be benchmarked when codspeed is enabled"""
    plugin = get_plugin(config)
    if plugin.is_codspeed_enabled:
        deselected = []
        selected = []
        for item in items:
            if should_benchmark_item(item):
                selected.append(item)
            else:
                deselected.append(item)
        config.hook.pytest_deselected(items=deselected)
        items[:] = selected


def _measure(
    plugin: CodSpeedPlugin,
    node: pytest.Item,
    config: pytest.Config,
    pedantic_options: PedanticOptions | None,
    fn: Callable[..., T],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> T:
    marker_options = BenchmarkMarkerOptions.from_pytest_item(node)
    random.seed(0)
    is_gc_enabled = gc.isenabled()
    if is_gc_enabled:
        gc.collect()
        gc.disable()
    try:
        uri, name = get_git_relative_uri_and_name(node.nodeid, config.rootpath)
        if pedantic_options is None:
            return plugin.instrument.measure(
                marker_options, name, uri, fn, *args, **kwargs
            )
        else:
            return plugin.instrument.measure_pedantic(
                marker_options, pedantic_options, name, uri
            )
    finally:
        # Ensure GC is re-enabled even if the test failed
        if is_gc_enabled:
            gc.enable()


def wrap_runtest(
    plugin: CodSpeedPlugin,
    node: pytest.Item,
    config: pytest.Config,
    fn: Callable[P, T],
) -> Callable[P, T]:
    @functools.wraps(fn)
    def wrapped(*args: P.args, **kwargs: P.kwargs) -> T:
        return _measure(plugin, node, config, None, fn, args, kwargs)

    return wrapped


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_protocol(item: pytest.Item, nextitem: pytest.Item | None):
    plugin = get_plugin(item.config)
    if not plugin.is_codspeed_enabled or not should_benchmark_item(item):
        # Defer to the default test protocol since no benchmarking is needed
        return None

    if has_benchmark_fixture(item):
        # Instrumentation is handled by the fixture
        return None

    # Wrap runtest and defer to default protocol
    item.runtest = wrap_runtest(plugin, item, item.config, item.runtest)
    return None


@pytest.hookimpl()
def pytest_sessionfinish(session: pytest.Session, exitstatus):
    plugin = get_plugin(session.config)
    if plugin.is_codspeed_enabled:
        plugin.instrument.report(session)
        if plugin.profile_folder:
            result_path = plugin.profile_folder / "results" / f"{os.getpid()}.json"
        else:
            # Default to a .codspeed folder in the root of the project.
            result_path = (
                session.config.rootpath / f".codspeed/results_{time() * 1000:.0f}.json"
            )
        data = {**get_environment_metadata(), **plugin.instrument.get_result_dict()}
        created = not result_path.parent.exists()
        result_path.parent.mkdir(parents=True, exist_ok=True)
        if created:
            (result_path.parent / ".gitignore").write_text("*\n")
        result_path.write_text(json.dumps(data, indent=2))

        # Local baseline comparison — only walltime runs carry per-benchmark
        # statistics (mean_ns).  Simulation / memory runs skip this silently.
        if not plugin.profile_folder and plugin.mode == MeasurementMode.WallTime:
            baseline_path = find_baseline(result_path.parent, result_path)
            if baseline_path is not None:
                try:
                    report = compare_results(baseline_path, result_path)
                    print_comparison_report(report, baseline_path)
                    if plugin.config.eval_report_path is not None:
                        from pytest_codspeed.eval_harness import EvalReport

                        eval_data = EvalReport.from_comparison(report).to_dict()
                        plugin.config.eval_report_path.parent.mkdir(
                            parents=True, exist_ok=True
                        )
                        plugin.config.eval_report_path.write_text(
                            json.dumps(eval_data, indent=2)
                        )
                except Exception:
                    # Never let comparison errors break a test run.
                    pass


class BenchmarkFixture:
    """The fixture that can be used to benchmark a function."""

    @property  # type: ignore
    def __class__(self):
        # Bypass the pytest-benchmark fixture class check
        # https://github.com/ionelmc/pytest-benchmark/commit/d6511e3474931feb4e862948128e0c389acfceec
        if IS_PYTEST_BENCHMARK_INSTALLED:
            from pytest_benchmark.fixture import (
                BenchmarkFixture as PytestBenchmarkFixture,
            )

            return PytestBenchmarkFixture
        return BenchmarkFixture

    def __init__(self, request: pytest.FixtureRequest):
        self.extra_info: dict = {}

        self._request = request
        self._config = self._request.config
        self._plugin = get_plugin(self._config)
        self._called = False

    def __call__(self, target: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
        if self._called:
            raise RuntimeError("The benchmark fixture can only be used once per test")
        self._called = True
        if self._plugin.is_codspeed_enabled:
            return _measure(
                self._plugin,
                self._request.node,
                self._config,
                None,
                target,
                args,
                kwargs,
            )
        else:
            return target(*args, **kwargs)

    def pedantic(
        self,
        target: Callable[..., T],
        args: tuple[Any, ...] = (),
        kwargs: dict[str, Any] = {},
        setup: Callable | None = None,
        teardown: Callable | None = None,
        rounds: int = 1,
        warmup_rounds: int = 0,
        iterations: int = 1,
    ):
        if self._called:
            raise RuntimeError("The benchmark fixture can only be used once per test")
        self._called = True
        pedantic_options = PedanticOptions(
            target=target,
            args=args,
            kwargs=kwargs,
            setup=setup,
            teardown=teardown,
            rounds=rounds,
            warmup_rounds=warmup_rounds,
            iterations=iterations,
        )
        if self._plugin.is_codspeed_enabled:
            return _measure(
                self._plugin,
                self._request.node,
                self._config,
                pedantic_options,
                target,
                args,
                kwargs,
            )
        else:
            args, kwargs = pedantic_options.setup_and_get_args_kwargs()
            result = target(*args, **kwargs)
            if pedantic_options.teardown is not None:
                pedantic_options.teardown(*args, **kwargs)
            return result


@pytest.fixture(scope="function")
def codspeed_benchmark(request: pytest.FixtureRequest) -> Callable:
    return BenchmarkFixture(request)


if not IS_PYTEST_BENCHMARK_INSTALLED:

    @pytest.fixture(scope="function")
    def benchmark(codspeed_benchmark, request: pytest.FixtureRequest):
        """
        Compatibility with pytest-benchmark
        """
        return codspeed_benchmark
