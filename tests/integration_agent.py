"""Real local-model planning with simulated desktop results; performs no desktop actions."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import multiprocessing as mp
import tempfile
import json
from epsilon.brain import Brain
from epsilon.core import Settings
from epsilon.agent import SemanticAgent
from epsilon.actions import WindowsEnvironment
from test_agent import Environment


class SimulatedEnvironment(Environment):
    def tools(self, domains, agent):
        # Actual production catalog and signatures; execution is deliberately simulated.
        return WindowsEnvironment(agent.brain).tools(domains, agent)
    def execute(self, name, fn, args):
        if name == "get_time":
            from epsilon.agent import Result
            self.calls.append(("__time__", "system", False))
            return Result(True, fn(**args), True)
        if name == "browser_new_tab":
            self.created_tab = True
            from epsilon.agent import Result
            return Result(True, "Opened one additional tab in the current browser.", True)
        if name == "browser_search":
            from epsilon.actions import resolved_search_query
            if not resolved_search_query(args.get("query", "")):
                from epsilon.agent import Result
                return Result(False, "Which topic should I search for?", data={"clarification": True})
            return self.browser_search(**args, create_new_tab=getattr(self, "created_tab", False))
        raise AssertionError("Unexpected tool in browser evaluation: " + name)


def main():
    b = Brain.__new__(Brain)
    b.config = Settings.load()
    b.model = sys.argv[1] if len(sys.argv) > 1 else b.config.model
    b.epoch, b.turn = mp.Value("i", 1), 1
    b.pending_confirmation = None
    b.emit = lambda *args: None
    cases = [
        ("open new tab in this browser and search this topic", "artificial intelligence", True, "artificial intelligence"),
        ("search cats inside this new tab", "", False, "cats"),
        ("now dogs", "cats", False, "dogs"),
        ("open a new tab and search this topic", "", None, None),
        ("What time is it?", "", False, "__time__"),
        ("quantum computing", "", True, "quantum computing"),
        ("Inside this Brave browser, open a new tab and search about artificial intelligence.", "", True, "artificial intelligence"),
    ]
    if len(sys.argv) > 2:
        cases = [case for case in cases if sys.argv[2] in case[0]]
    with tempfile.TemporaryDirectory() as tmp:
        for i, (request, topic, create_new_tab, query) in enumerate(cases):
            b.history = [{"role":"user", "content":"Tell me about "+topic}, {"role":"assistant", "content":"We are discussing "+topic}] if topic else []
            if request == "now dogs":
                b.history = [{"role":"user", "content":"Search cats in this browser"},
                             {"role":"assistant", "content":"[Tool report] Searched for cats in Brave."}]
            env = SimulatedEnvironment()
            agent = SemanticAgent(b, env, Path(tmp)/f"{i}.json")
            original_json = agent._json
            def traced(*args, original_json=original_json, **kwargs):
                result = original_json(*args, **kwargs)
                print(json.dumps({"decision": result}), flush=True)
                return result
            agent._json = traced
            if topic: agent.state.update(topic=topic, last_goal="Search "+topic)
            if request == "quantum computing":
                agent.state.update(pending_goal="Open a new tab in this browser and search the topic",
                                   pending_question="Which topic should I search for?")
            reply = agent.run(request)
            passed = (not env.calls and bool(agent.state.get("pending_question"))) if query is None else bool(env.calls and query in env.calls[0][0].lower() and env.calls[0][2] == create_new_tab and len(env.calls)==1)
            passed = passed and all(r["ok"] or r["data"].get("clarification") for r in agent.last_results)
            print(json.dumps({"request":request,"calls":env.calls,"reply":reply,"passed":passed}), flush=True)
            assert passed, request

if __name__ == "__main__": main()
