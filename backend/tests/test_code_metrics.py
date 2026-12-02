import pytest
from sqlalchemy import func, select

from app import code_metrics, codequality, config, db, llm, models as m, progress, provider_quota


@pytest.mark.parametrize("code, expected", [
    ("int main(){int a=1;return a;}", "O(1)"),
    ("int main(){int n=10;for(int i=0;i<n;i++){}return 0;}", "O(n)"),
    ("int main(){int n=10;for(int i=0;i<n;i++){for(int j=0;j<n;j++){}}return 0;}", "O(n*n)"),
    ("int main(){int n=10;for(int i=1;i<n;i*=2){}return 0;}", "O(log(n))"),
    ("int main(){int n=10;for(int i=0;i<n;i++){for(int j=0;j<i;j++){}}return 0;}", "O(n*n)"),
])
def test_recognizable_for_bounds_are_symbolic_upper_bounds(code, expected):
    assert code_metrics.analyze(code)["time"]["value"] == expected


@pytest.mark.parametrize("code", [
    "int f(int n){if(n<2)return 1;return f(n-1)+f(n-2);}",
    "int main(){int i=0;while(i<10){i++;}return 0;}",
    "int main(){int i=0;for(;i<10;){}return 0;}",
    "int main(){int n=10;for(int i=0;i<n;i++){n++;}return 0;}",
    "int main(){int n=10;for(int i=0;i<n;i++){i--;}return 0;}",
])
def test_unproven_control_flow_does_not_receive_a_complexity_guess(code):
    assert code_metrics.analyze(code)["time"]["value"] is None


def test_comments_and_strings_do_not_count_as_control_flow():
    code = 'int main(){/* for(;;){ while(1){} } */ const char *s="{{for while}}";return 0;}'
    result = code_metrics.analyze(code)
    assert result["facts"]["controls"] == 0
    assert result["parseStatus"] == "parsed"
    assert result["metrics"]["control"]["score"] is None


def test_c_and_cpp_parse_and_incomplete_sources_keep_missing_results():
    assert code_metrics.analyze("int main(){return 0;}", "GNU C++17")["parseStatus"] == "parsed"
    invalid = code_metrics.analyze("int main( { return ;")
    assert invalid["parseStatus"] == "syntax_error"
    assert all(item["score"] is None for item in invalid["metrics"].values())
    assert code_metrics.analyze("print(1)", "Python")["parseStatus"] == "unsupported"


def test_consistent_indentation_widths_are_accepted():
    for indent in ("  ", "    ", "\t"):
        result = code_metrics.analyze(f"int main(){{\n{indent}int x=0;\n{indent}return x;\n}}")
        assert result["metrics"]["layout"]["score"] == 1
    bad = code_metrics.analyze("int main(){\n    int x=0;\nreturn x;\n}")
    assert bad["metrics"]["layout"]["score"] == .5
    assert 3 in bad["metrics"]["layout"]["lines"]


def test_fixed_arrays_and_multidimensional_variable_storage():
    fixed = code_metrics.analyze("#define SIZE 100\nint main(){int a[SIZE];return 0;}")
    assert fixed["space"]["value"] == "O(1)"
    variable = code_metrics.analyze("int main(){int n=2,m=3; int a[n][m];return 0;}")
    assert variable["space"]["value"] in ("O(n*m)", "O(m*n)")
    dynamic = code_metrics.analyze("int main(){int *p=new int[10];delete[] p;return 0;}", "C++")
    assert dynamic["space"]["value"] is None


def test_local_queue_completes_without_api_key_and_preserves_previous_results(demo, monkeypatch):
    UID = "2500000001"

    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "")
    monkeypatch.setattr(llm, "call_json", lambda *a, **k: pytest.fail("local portrait called a model"))
    with db.session_scope() as s:
        source = m.Submission(server_id=demo["server_id"], submission_id=980001, user_id=UID,
            problem_id=406, submit_time=db.now(), language="C", judgement="AC", detail_status="done")
        s.add(source)
        s.add(m.SourceSnapshot(server_id=source.server_id, submission_id=source.submission_id,
            source_bytes=b"int main(){\n    return 0;\n}", encoding="utf-8"))
        s.flush()
        row = codequality.enqueue(s, source, "C")
        ident = row.id
        archived = m.CodeAnalysis(user_id=UID, course="C", server_id=source.server_id,
            problem_id=source.problem_id, submission_id=source.submission_id, fingerprint="old-paid",
            version=codequality.VERSION, model="deepseek-flash", state="retry", result={"saved": True})
        s.add(archived)
    assert codequality.run_pending() == 1
    assert codequality.run_pending() == 0
    with db.session_scope() as s:
        row = s.get(m.CodeAnalysis, ident)
        assert row.state == "ready" and row.model == code_metrics.VERSION
        assert row.result["method"] == code_metrics.VERSION
        assert codequality.enqueue(s, source, "C").id == ident
        old = s.scalar(select(m.CodeAnalysis).where(m.CodeAnalysis.fingerprint == "old-paid"))
        assert old.state == "superseded" and old.result == {"saved": True}
        assert s.scalar(select(func.count()).select_from(m.LlmCall)) == 0


def test_quota_exhaustion_uses_balance_checks_and_resumes_after_recharge(database, monkeypatch):
    import httpx

    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "test-only-key")
    monkeypatch.setattr(config, "OFFICIAL_DEEPSEEK", True)
    monkeypatch.setattr(provider_quota, "_cache", {})
    now = [100.]
    monkeypatch.setattr(provider_quota.time, "monotonic", lambda: now[0])
    calls = []
    def post(*args, **kwargs):
        calls.append("generation")
        return httpx.Response(402, json={"error": {"type": "insufficient_balance_error"}})
    monkeypatch.setattr(llm.httpx, "post", post)
    with pytest.raises(llm.LLMUnavailable) as first:
        llm._http_backend([], False, None, 0)
    assert first.value.status == 402
    for _ in range(5):
        with pytest.raises(llm.LLMUnavailable):
            llm._http_backend([], False, None, 0)
    assert calls == ["generation"]
    balance = [False]
    def check(*args, **kwargs):
        calls.append("balance")
        return httpx.Response(200, json={"is_available": balance[0]})
    monkeypatch.setattr(provider_quota.httpx, "get", check)
    now[0] += provider_quota.CHECK_SECONDS
    with pytest.raises(llm.LLMUnavailable):
        provider_quota.ensure_available()
    balance[0] = True
    now[0] += provider_quota.CHECK_SECONDS
    provider_quota.ensure_available()
    assert calls == ["generation", "balance", "balance"]


def test_local_style_does_not_fabricate_understanding_or_efficiency():
    result = code_metrics.analyze("int main(){\n    return 0;\n}", "C", "AC")
    for key in ("understand", "design", "test", "efficiency"):
        assert result["metrics"][key]["score"] is None


def test_default_portrait_pipeline_uses_no_model_with_an_empty_key(demo, monkeypatch):
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "")
    monkeypatch.setattr(llm, "call_json", lambda *a, **k: pytest.fail("portrait called a model"))
    from app import catalog
    with db.session_scope() as s:
        keys = catalog.visible_problems(s, "2500000001", "C")
        s.get(m.Server, demo["server_id"]).code = "real-static-test"
    monkeypatch.setattr(catalog, "visible_problems",
                        lambda s, uid, course: keys if uid == "2500000001" and course == "C" else {})
    assert codequality.queue_next_student()
    while codequality.run_pending():
        pass
    with db.session_scope() as s:
        data = progress.build(s, "2500000001", "C", visible=keys)
        portrait = data["portrait"]
        assert portrait["analysis"]["ready"] == portrait["analysis"]["total"]
        assert portrait["analysis"]["pending"] == 0
        assert all(d["low"] <= d["value"] <= d["high"]
                   for d in portrait["style"]["dimensions"] if d["value"] is not None)
        before = s.scalar(select(func.count()).select_from(m.CodeAnalysis))
    assert not codequality.queue_next_student()
    with db.session_scope() as s:
        progress.build(s, "2500000001", "C", visible=keys)
        assert s.scalar(select(func.count()).select_from(m.CodeAnalysis)) == before
        assert s.scalar(select(func.count()).select_from(m.LlmCall)) == 0


def test_legacy_cr_line_endings_preserve_source_positions():
    source = "#include <stdio.h> \rint main(){\r    return 0;\r}"
    result = code_metrics.analyze(source, "GNU C/C++")
    assert result["parseStatus"] == "parsed"
    assert result["metrics"]["layout"]["lines"] == [3]
