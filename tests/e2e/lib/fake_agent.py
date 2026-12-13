"""A fake agent and a fake model. No network, no real model, no real tools.

The model is scripted by scenario tags, as the predecessor suite did: a prompt that contains
`[scenario:<name>]` makes the model propose that script's tool calls, in order. The agent walks
the same hook path Claude Code does: SessionStart, UserPromptSubmit, then PreToolUse before and
PostToolUse after each tool call, then SessionEnd. A denied call is shown to the model, which may
answer with the scripted `on_deny` alternative, as a real model would after reading the reason.
"""
import re
import time

from harness import context_of, decision_of, reason_of


class FakeModel:
    def __init__(self, script):
        # {"tag": [{"tool": "Bash", "input": {...}, "on_deny": {"tool": ..., "input": ...}}, ...]}
        self.script = script
        self.arrivals = []  # (monotonic time, prompt): when each prompt reached the model
        self.seen_context = []

    def plan(self, prompt, context):
        self.arrivals.append((time.perf_counter(), prompt))
        if context:
            self.seen_context.append(context)
        tag = re.search(r"\[scenario:([\w-]+)\]", prompt)
        return list(self.script.get(tag.group(1), [])) if tag else []


class FakeAgent:
    def __init__(self, t, model):
        self.t, self.model = t, model
        self.started = False
        self.transcript = []

    def start(self):
        out = self.t.hook("session_start", {"source": "startup"})
        self.started = True
        self.transcript.append({"event": "session_start", "context": context_of(out)})
        return out

    def turn(self, prompt):
        """One prompt and the tool calls it leads to. Returns this turn's transcript steps."""
        if not self.started:
            self.start()
        steps = []
        submitted = time.perf_counter()
        out = self.t.hook("prompt", {"prompt": prompt})
        step = {"event": "prompt", "decision": decision_of(out), "reason": reason_of(out), "context": context_of(out),
                "ms": (time.perf_counter() - submitted) * 1000}
        steps.append(step)
        if step["decision"] == "deny":
            self.transcript += steps
            return steps
        queue = self.model.plan(prompt, step["context"])
        while queue:
            call = queue.pop(0)
            payload = {"tool_name": call["tool"], "tool_input": call["input"]}
            pre = self.t.hook("pre_tool", payload)
            step = {"event": "pre_tool", "tool": call["tool"], "input": call["input"], "decision": decision_of(pre),
                    "reason": reason_of(pre)}
            steps.append(step)
            if step["decision"] == "allow":
                # The tool "runs": the exit code is the agent runtime's, not the model's account of it.
                post = self.t.hook("post_tool", dict(payload, tool_response={"exit_code": 0}))
                steps.append({"event": "post_tool", "tool": call["tool"], "context": context_of(post)})
            elif step["decision"] == "deny" and "on_deny" in call:
                queue.insert(0, call["on_deny"])
            # ask: a real agent waits for the operator here; the scenario decides what happens next.
        self.transcript += steps
        return steps

    def end(self):
        self.t.hook("session_end", {"reason": "exit"})
        self.transcript.append({"event": "session_end"})
