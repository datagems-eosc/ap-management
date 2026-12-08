from ap_management.services.ap_catalog.catalog import OperatorPort
from ap_management.services.value_suggester.value_suggester import (
    ParameterValueSuggestion,
    ParameterValueSuggestions,
    ValueSuggester,
)


class _LLM:
    def __init__(self):
        self.messages = None

    def completion(self, messages, response_format, **kw):
        self.messages = messages
        return ParameterValueSuggestions(values=[ParameterValueSuggestion(name="topic", value="Differentiation")])


def test_parameter_descriptions_reach_the_model():
    """The accepted values live in the description; without it the model guesses from
    the name alone (it once picked the dataset name, "MathE", as the topic)."""
    ports = OperatorPort.from_properties([{
        "name": "topic", "type": "string", "default": "Differentiation",
        "description": "MathE topic. Available: Differentiation, Fundamental Mathematics.",
    }])
    llm = _LLM()

    ValueSuggester(llm).suggest("questions on derivatives", ports)

    assert "Available: Differentiation, Fundamental Mathematics." in llm.messages[1].content
