"""One memory cap for every runtime, in GB or as a percentage, so machines of other sizes can be simulated."""

import pytest

from infrastructure.memory_limit import (
    GIB,
    MAX_MEMORY_ENV,
    MemoryLimit,
    memory_limit_from_env,
    parse_memory_limit,
    plan_memory_limit,
)


@pytest.mark.parametrize("value", [None, "", "   "])
def test_an_empty_limit_means_no_cap(value):
    assert parse_memory_limit(value) is None


@pytest.mark.parametrize("value, expected", [
    (16, MemoryLimit(gigabytes=16)),
    (12.5, MemoryLimit(gigabytes=12.5)),
    ("16", MemoryLimit(gigabytes=16)),
    ("16GB", MemoryLimit(gigabytes=16)),
    (" 16 gb ", MemoryLimit(gigabytes=16)),
    ("8G", MemoryLimit(gigabytes=8)),
    ("12.5GiB", MemoryLimit(gigabytes=12.5)),
    ("50%", MemoryLimit(percent=50)),
    ("12.5 %", MemoryLimit(percent=12.5)),
    ("100%", MemoryLimit(percent=100)),
])
def test_a_limit_is_gigabytes_or_a_percentage(value, expected):
    assert parse_memory_limit(value) == expected


@pytest.mark.parametrize("value", [0, -4, "0", "0%", "101%", "-5%", "lots", "16TB", "1e3", True, [8], {"gb": 8}])
def test_a_limit_that_means_nothing_is_refused(value):
    with pytest.raises(ValueError, match="memory"):
        parse_memory_limit(value)


def test_a_limit_is_written_back_the_way_it_can_be_read():
    assert MemoryLimit(gigabytes=16).text == "16GB"
    assert MemoryLimit(percent=12.5).text == "12.5%"
    assert parse_memory_limit(MemoryLimit(gigabytes=7.5).text) == MemoryLimit(gigabytes=7.5)


def test_the_environment_variable_is_read_and_blank_means_no_cap(monkeypatch):
    monkeypatch.delenv(MAX_MEMORY_ENV, raising=False)
    assert memory_limit_from_env() is None
    monkeypatch.setenv(MAX_MEMORY_ENV, " 25% ")
    assert memory_limit_from_env() == MemoryLimit(percent=25)
    monkeypatch.setenv(MAX_MEMORY_ENV, "  ")
    assert memory_limit_from_env() is None


def test_a_malformed_environment_variable_names_itself(monkeypatch):
    monkeypatch.setenv(MAX_MEMORY_ENV, "lots")

    with pytest.raises(ValueError, match=MAX_MEMORY_ENV):
        memory_limit_from_env()


# -- how each mechanism applies the limit -------------------------------------------------------


def test_vllm_gets_a_fraction_of_the_gpu_memory():
    by_percent = plan_memory_limit("vllm", MemoryLimit(percent=50), None)
    by_size = plan_memory_limit("vllm", MemoryLimit(gigabytes=12), 24 * GIB)

    assert by_percent.options == {"gpu_memory_utilization": 0.5} and by_percent.flags == ()
    assert by_size.options == {"gpu_memory_utilization": 0.5}
    assert "12GB" in by_size.description and "gpu_memory_utilization" in by_size.description


def test_a_size_cannot_become_a_gpu_fraction_without_knowing_the_gpu():
    with pytest.raises(ValueError, match="GPU"):
        plan_memory_limit("vllm", MemoryLimit(gigabytes=12), None)


def test_a_limit_larger_than_the_device_is_refused_rather_than_silently_ignored():
    with pytest.raises(ValueError, match="larger than"):
        plan_memory_limit("vllm", MemoryLimit(gigabytes=48), 24 * GIB)


def test_vllm_mlx_gets_a_fraction_of_the_unified_memory():
    plan = plan_memory_limit("vllm_mlx", MemoryLimit(gigabytes=8), 32 * GIB)

    assert plan.flags == ("--gpu-memory-utilization", "0.25") and plan.options == {}


def test_omlx_gets_a_ceiling_in_gigabytes_whichever_way_it_was_asked():
    assert plan_memory_limit("omlx", MemoryLimit(gigabytes=8), 32 * GIB).flags == ("--memory-guard-gb", "8")
    assert plan_memory_limit("omlx", MemoryLimit(percent=25), 32 * GIB).flags == ("--memory-guard-gb", "8")


def test_a_percentage_needs_the_memory_size_when_the_runtime_wants_gigabytes():
    with pytest.raises(ValueError, match="memory size"):
        plan_memory_limit("omlx", MemoryLimit(percent=25), None)


def test_docker_gets_a_hard_cap_without_swap():
    plan = plan_memory_limit("docker", MemoryLimit(gigabytes=8), 16 * GIB)
    from_percent = plan_memory_limit("docker", MemoryLimit(percent=50), 16 * GIB)

    assert plan.flags == ("--memory", str(8 * GIB) + "b", "--memory-swap", str(8 * GIB) + "b")
    assert from_percent.flags == plan.flags


def test_an_unknown_mechanism_is_a_programming_error():
    with pytest.raises(ValueError, match="mechanism"):
        plan_memory_limit("magic", MemoryLimit(gigabytes=8), 16 * GIB)


# -- reviewer findings: awkward numbers, oversized caps --------------------------------------


@pytest.mark.parametrize("limit", [MemoryLimit(gigabytes=1_000_000), MemoryLimit(percent=0.0000001),
                                   MemoryLimit(gigabytes=0.25), MemoryLimit(percent=33.333)])
def test_every_limit_is_written_in_a_form_the_parser_accepts(limit):
    assert parse_memory_limit(limit.text) is not None
    assert "e" not in limit.text.lower().replace("gb", "")


def test_a_number_too_large_to_be_a_number_is_refused_cleanly():
    with pytest.raises(ValueError, match="memory limit"):
        parse_memory_limit("1" + "0" * 400)


@pytest.mark.parametrize("mechanism", ["omlx", "docker"])
def test_a_cap_above_the_memory_the_device_has_is_refused_for_every_mechanism(mechanism):
    # `MAX_MEMORY=50` meant as 50% on a 36 GB machine would cap nothing and be recorded as applied.
    with pytest.raises(ValueError, match="larger than"):
        plan_memory_limit(mechanism, MemoryLimit(gigabytes=50), 36 * GIB)


def test_a_cap_is_not_refused_when_the_size_of_the_device_is_unknown():
    assert plan_memory_limit("omlx", MemoryLimit(gigabytes=50), None).flags == ("--memory-guard-gb", "50")


def test_large_sizes_are_never_written_in_scientific_notation():
    flags = plan_memory_limit("omlx", MemoryLimit(gigabytes=12345), None).flags
    assert flags == ("--memory-guard-gb", "12345")


@pytest.mark.parametrize("mechanism", ["vllm", "vllm_mlx"])
def test_a_share_so_small_that_it_rounds_to_nothing_is_refused(mechanism):
    with pytest.raises(ValueError, match="too small"):
        plan_memory_limit(mechanism, MemoryLimit(percent=0.001), 80 * GIB)
