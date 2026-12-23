import json
import subprocess
from datetime import date

import pytest

from aivc import llm as llm_mod
from aivc.agy_cli import AgyCLIClient, AgyCLIError
from aivc.config import load_config
from aivc.llm import LLMCache, LLMScorer, _is_fatal, cache_key
from aivc.models import NewsItem, Paper, make_news_id
from aivc.news_llm import NewsExtractor, legacy_news_cache_key, news_cache_key

ANN = {
    "tasks": ["perturbation_response_prediction"],
    "paradigms": ["flow_matching_diffusion_ot"],
    "datasets_used": ["Norman"],
    "releases_new_dataset": False,
    "new_dataset_names": [],
    "circle": "core",
    "relevance": 9,
    "novelty_zh": "提出新的细胞扰动建模方法。",
    "summary_zh": "本文提出一种面向单细胞扰动响应预测的新方法。",
    "why_it_matters_zh": "在多个扰动基准上表现领先。",
    "limitations_zh": "摘要未提及。",
    "novelty_score": 8,
    "rigor_score": 8,
    "impact_score": 8,
}

NEWS_ANN = {
    "event_type": "funding",
    "relevance": 9,
    "companies": ["Tahoe"],
    "investors": ["VC Alpha"],
    "amount_usd": 120000000,
    "round": "Series B",
    "summary_zh": "Tahoe 完成大额融资用于大规模扰动数据构建。",
    "significance_zh": "加速虚拟细胞基础模型的数据基础设施建设。",
}


@pytest.fixture
def cfg(config_dir):
    c = load_config(config_dir)
    c.llm.concurrency = 1
    return c


def paper(i=1):
    return Paper(
        id=f"arxiv:2612.{i:05d}",
        title=f"Virtual cell flow matching {i}",
        source="arxiv",
        abstract="We predict perturbation responses on single-cell data.",
        first_seen=date(2026, 12, 20),
    )


def news_item(i=1):
    return NewsItem(
        id=make_news_id(f"https://example.com/news/{i}"),
        title=f"Tahoe raises funding for virtual cell platform {i}",
        url=f"https://example.com/news/{i}",
        source="Example",
        published=date(2026, 12, 20),
        first_seen=date(2026, 12, 20),
    )


def runner_returning(payload, rc=0, stderr="", calls=None, raw_stdout=None):
    def run(cmd, **kw):
        if calls is not None:
            calls.append((cmd, kw))
        stdout = raw_stdout if raw_stdout is not None else (
            json.dumps(payload, ensure_ascii=False) if payload is not None else ""
        )
        return subprocess.CompletedProcess(cmd, rc, stdout=stdout, stderr=stderr)

    return run


def test_build_cmd_uses_tight_p_equals_and_flags():
    cmd = AgyCLIClient().build_cmd("gemini-helium-medium", "--starts-with-dash\nline2", {"type": "object"})
    assert cmd[0] == "agy"
    assert cmd[cmd.index("--model") + 1] == "gemini-helium-medium"
    assert cmd[cmd.index("--output-format") + 1] == "json"
    assert "--disable-slash-commands" in cmd
    assert "--json-schema" in cmd
    assert cmd[-1] == "-p=--starts-with-dash\nline2"
    assert "-p" not in cmd


def test_create_returns_tool_use_block_and_combines_prompts():
    calls = []
    c = AgyCLIClient(
        runner=runner_returning(
            {"status": "SUCCESS", "structured_output": ANN, "duration_seconds": 4.2, "usage": {"total_tokens": 100}},
            calls=calls,
        )
    )
    resp = c.messages.create(
        model="gemini-helium-medium",
        max_tokens=1024,
        system="系统指令内容",
        messages=[{"role": "user", "content": "标题：Virtual Cell"}],
        tools=[{"input_schema": {"type": "object"}}],
    )
    assert resp.content[0].type == "tool_use"
    assert resp.content[0].input == ANN
    assert resp.duration_seconds == 4.2
    cmd, kw = calls[0]
    assert kw["input"] == ""
    p_arg = next(a for a in cmd if a.startswith("-p="))
    assert "系统指令内容" in p_arg and "标题：Virtual Cell" in p_arg


def test_create_parses_last_json_line_when_stdout_has_prefix():
    raw = "warning: minor notice\n" + json.dumps({"status": "SUCCESS", "structured_output": ANN})
    c = AgyCLIClient(runner=runner_returning(None, raw_stdout=raw))
    resp = c.messages.create(
        model="gemini-helium-medium",
        system="s",
        messages=[{"content": "u"}],
        tools=[{"input_schema": {}}],
    )
    assert resp.content[0].input == ANN


def test_missing_structured_output_raises_retryable_value_error():
    c = AgyCLIClient(runner=runner_returning({"status": "SUCCESS", "response": "hi"}))
    with pytest.raises(ValueError, match="structured_output"):
        c.messages.create(
            model="gemini-helium-medium",
            system="s",
            messages=[{"content": "u"}],
            tools=[{"input_schema": {}}],
        )


def test_non_json_stdout_raises_value_error():
    c = AgyCLIClient(runner=runner_returning(None, raw_stdout="plain text"))
    with pytest.raises(ValueError, match="JSON"):
        c.messages.create(
            model="gemini-helium-medium",
            system="s",
            messages=[{"content": "u"}],
            tools=[{"input_schema": {}}],
        )


@pytest.mark.parametrize(
    "rc,payload,stderr",
    [
        (1, None, "Error: Not logged in. Please run agy login."),
        (1, {"status": "ERROR", "error": "Quota exceeded for gemini-helium-medium"}, ""),
        (1, {"status": "ERROR", "error": 'invalid model selection (--model "bad")'}, ""),
        (0, {"status": "ERROR", "error": "Account on hold / authentication failed"}, ""),
    ],
)
def test_auth_quota_model_errors_are_fatal(rc, payload, stderr):
    c = AgyCLIClient(runner=runner_returning(payload, rc=rc, stderr=stderr))
    with pytest.raises(AgyCLIError) as ei:
        c.messages.create(
            model="gemini-helium-medium",
            system="s",
            messages=[{"content": "u"}],
            tools=[{"input_schema": {}}],
        )
    assert ei.value.fatal is True and _is_fatal(ei.value)


def test_transient_cli_error_and_timeout_are_not_fatal():
    c1 = AgyCLIClient(runner=runner_returning({"status": "ERROR", "error": "temporary server busy"}, rc=1))
    with pytest.raises(AgyCLIError) as e1:
        c1.messages.create(model="m", system="s", messages=[{"content": "u"}], tools=[{"input_schema": {}}])
    assert e1.value.fatal is False and not _is_fatal(e1.value)

    def timeout_run(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 1)

    c2 = AgyCLIClient(runner=timeout_run)
    with pytest.raises(AgyCLIError) as e2:
        c2.messages.create(model="m", system="s", messages=[{"content": "u"}], tools=[{"input_schema": {}}])
    assert e2.value.fatal is False and not _is_fatal(e2.value)


def test_command_not_found_is_fatal():
    def missing_run(cmd, **kw):
        raise FileNotFoundError("agy")

    c = AgyCLIClient(runner=missing_run)
    with pytest.raises(AgyCLIError) as ei:
        c.messages.create(model="m", system="s", messages=[{"content": "u"}], tools=[{"input_schema": {}}])
    assert ei.value.fatal is True and _is_fatal(ei.value)


def test_auto_probe_order_prefers_api_openai_agy_claude(cfg, tmp_path, monkeypatch):
    cfg.llm.backend = "auto"
    # 1) agy + claude 都可用、无 API key -> 选 agy_cli
    monkeypatch.setattr(llm_mod, "cli_available", lambda cmd: True)
    s1 = LLMScorer(cfg, LLMCache(tmp_path / "c1.jsonl"))
    assert s1.backend == "agy_cli" and s1.effective_model == "gemini-helium-medium" and s1.available

    # 2) 有 OPENAI_API_KEY -> 优先于 agy_cli
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")
    s2 = LLMScorer(cfg, LLMCache(tmp_path / "c2.jsonl"))
    assert s2.backend == "openai_compat"

    # 3) 同时有 ANTHROPIC_API_KEY -> 优先于 openai_compat 和 agy_cli
    s3 = LLMScorer(cfg, LLMCache(tmp_path / "c3.jsonl"), api_key="sk-ant")
    assert s3.backend == "api"

    # 4) 无 key、只有 claude 可用 -> 回退到 claude_cli
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(llm_mod, "cli_available", lambda cmd: cmd == cfg.llm.cli_command)
    s4 = LLMScorer(cfg, LLMCache(tmp_path / "c4.jsonl"))
    assert s4.backend == "claude_cli" and s4.effective_model == cfg.llm.model


def test_explicit_agy_cli_backend(cfg, tmp_path, monkeypatch):
    cfg.llm.backend = "agy_cli"
    monkeypatch.setattr(llm_mod, "cli_available", lambda cmd: False)
    assert LLMScorer(cfg, LLMCache(tmp_path / "c1.jsonl")).backend is None

    monkeypatch.setattr(llm_mod, "cli_available", lambda cmd: cmd == cfg.llm.agy_command)
    s = LLMScorer(cfg, LLMCache(tmp_path / "c2.jsonl"), api_key="sk-ant")
    assert s.backend == "agy_cli" and s.effective_model == "gemini-helium-medium"


def test_paper_scoring_and_cache_key_isolation(cfg, tmp_path, monkeypatch):
    monkeypatch.setattr(llm_mod, "cli_available", lambda cmd: cmd == cfg.llm.agy_command)
    cache_path = tmp_path / "llm.jsonl"
    s = LLMScorer(cfg, LLMCache(cache_path))
    assert s.backend == "agy_cli"
    calls = []
    s._client.runner = runner_returning({"status": "SUCCESS", "structured_output": ANN}, calls=calls)
    p = paper(1)
    out, st = s.score_papers([p])
    assert st.scored == 1 and st.api_calls == 1 and len(calls) == 1
    assert out[0].llm_status == "scored" and out[0].llm.model == "gemini-helium-medium"
    cmd = calls[0][0]
    assert cmd[cmd.index("--model") + 1] == "gemini-helium-medium"

    rows = [json.loads(line) for line in cache_path.read_text(encoding="utf-8").splitlines()]
    assert rows[0]["backend"] == "agy_cli" and rows[0]["model"] == "gemini-helium-medium"
    assert rows[0]["key"] == cache_key(p, "gemini-helium-medium", cfg.llm.prompt_version, "agy_cli")
    assert rows[0]["key"] != cache_key(p, cfg.llm.model, cfg.llm.prompt_version, "claude_cli")
    assert rows[0]["key"] != cache_key(p, cfg.llm.model, cfg.llm.prompt_version, "api")


def test_news_extraction_uses_agy_model_and_isolated_cache_key(cfg, tmp_path, monkeypatch):
    monkeypatch.setattr(llm_mod, "cli_available", lambda cmd: cmd == cfg.llm.agy_command)
    cache_path = tmp_path / "news_llm.jsonl"
    scorer = LLMScorer(cfg, LLMCache(cache_path))
    calls = []
    scorer._client.runner = runner_returning({"status": "SUCCESS", "structured_output": NEWS_ANN}, calls=calls)

    ext = NewsExtractor(cfg, LLMCache(cache_path), scorer=scorer)
    assert ext.model == "gemini-helium-medium"
    it = news_item(1)
    out, st = ext.extract([(it, "Tahoe raised $120M Series B for virtual cell data.")])
    assert st.scored == 1 and st.api_calls == 1 and len(calls) == 1
    assert out[0].llm_status == "scored" and out[0].llm.model == "gemini-helium-medium"
    assert calls[0][0][calls[0][0].index("--model") + 1] == "gemini-helium-medium"

    rows = [json.loads(line) for line in cache_path.read_text(encoding="utf-8").splitlines()]
    assert rows[0]["backend"] == "agy_cli" and rows[0]["model"] == "gemini-helium-medium"
    expected_key = news_cache_key(
        it, "Tahoe raised $120M Series B for virtual cell data.", "gemini-helium-medium",
        cfg.pipeline.news.prompt_version, "agy_cli",
    )
    assert rows[0]["key"] == expected_key
    assert expected_key != news_cache_key(
        it, "Tahoe raised $120M Series B for virtual cell data.", cfg.llm.model,
        cfg.pipeline.news.prompt_version, "claude_cli",
    )
    assert expected_key != legacy_news_cache_key(
        it, "Tahoe raised $120M Series B for virtual cell data.", cfg.llm.model,
        cfg.pipeline.news.prompt_version,
    )


def test_news_fatal_error_trips_circuit_breaker_immediately(cfg, tmp_path, monkeypatch):
    monkeypatch.setattr(llm_mod, "cli_available", lambda cmd: cmd == cfg.llm.agy_command)
    scorer = LLMScorer(cfg, LLMCache(tmp_path / "news_llm.jsonl"))
    calls = []
    scorer._client.runner = runner_returning(
        {"status": "ERROR", "error": "Quota exceeded"}, rc=1, calls=calls
    )
    ext = NewsExtractor(cfg, LLMCache(tmp_path / "news_llm.jsonl"), scorer=scorer)
    out, st = ext.extract([(news_item(1), "s1"), (news_item(2), "s2"), (news_item(3), "s3")])
    assert len(calls) == 1
    assert st.disabled_reason and st.errors == 1
    assert all(x.llm_status == "unscored" and x.llm_skip_reason == "llm_disabled" for x in out)
