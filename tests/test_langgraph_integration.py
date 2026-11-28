"""Integration checks run only when the pinned LangGraph dependencies are installed."""
import importlib.util
import unittest

HAS_LANGGRAPH = importlib.util.find_spec("langgraph") is not None


@unittest.skipUnless(HAS_LANGGRAPH, "LangGraph dependency is not installed in this workspace")
class LangGraphIntegrationTests(unittest.TestCase):
    def test_graph_module_imports_and_exposes_factory(self):
        from glow_independence.workflow import create_graph
        self.assertTrue(callable(create_graph))


if __name__ == "__main__":
    unittest.main(verbosity=2)
