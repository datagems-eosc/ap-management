"""The LLM wrapper: its settings must not break a call to any model of the gateway."""
import ap_management.internal.llm as llm_module
from ap_management.internal.llm import LLM


def test_a_gpt_5_model_gets_no_temperature_it_refuses(monkeypatch):
    """litellm refuses temperature 0 for a gpt-5 model before the call; every plan reading
    the datasets through the query strategy (Luna) failed with a 500 on 2026-12-21."""
    real = llm_module.completion
    monkeypatch.setattr(llm_module, "completion", lambda **kw: real(**kw, mock_response="SELECT 1"))
    assert LLM("http://unused", "openai/aws_gpt-5.6-luna").text("q") == "SELECT 1"
    assert LLM("http://unused", "openai/moma-default").text("q") == "SELECT 1"
