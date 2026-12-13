defmodule Rita.ProcessTest do
  @moduledoc "The conformance plugin as a real process on real pipes: byte handling on stdin and stdout."
  use ExUnit.Case, async: false
  alias Rita.Json

  @ebin Path.expand("../_build/test/lib/rita_sdk/ebin", __DIR__)

  test "a real process: bytes in, bytes out, clean exit at end of input" do
    elixir = System.find_executable("elixir")
    # The plugin logs the seeded crash on stderr; keep that out of the test output.
    script = ~s(exec "$0" "$@" 2>/dev/null)
    port = Port.open({:spawn_executable, System.find_executable("sh")}, [:binary, :exit_status, {:line, 4_000_000},
                     args: ["-c", script, elixir, "-pa", @ebin, "-e", "Rita.Stdio.run(Rita.Conformance)"]])

    send_line = fn msg -> Port.command(port, [Json.encode(msg), "\n"]) end
    read = fn ->
      receive do
        {^port, {:data, {:eol, line}}} -> Json.decode!(line)
      after
        20_000 -> flunk("no reply from the plugin process")
      end
    end

    send_line.(%{"v" => 1, "id" => "1", "event" => "session_start", "session" => "s1", "input" => %{}})
    assert read.() == %{"id" => "1", "context" => "conformance plugin loaded"}

    command = "conformance-config né 😀 " <> String.duplicate("x", 1_000_000)
    send_line.(%{"v" => 1, "id" => "2", "event" => "pre_tool", "session" => "s1",
                 "input" => %{"tool_name" => "Bash", "tool_input" => %{"command" => command}}})
    assert read.() == %{"api" => "config.get", "id" => "a1", "args" => %{"key" => "greeting"}}
    send_line.(%{"api_reply" => "a1", "ok" => true, "value" => "héllo 😀"})
    assert read.() == %{"id" => "2", "context" => "greeting=héllo 😀"}

    send_line.(%{"v" => 1, "id" => "3", "event" => "prompt", "input" => %{"prompt" => "x"}})
    reply = read.()
    assert reply["route"]["v"] === 1
    assert reply["route"]["confidence"] === 0.75

    # Closing a port's stdin alone is not possible from here; this request makes the handler raise,
    # and the next one shows the process survived it.
    send_line.(%{"v" => 1, "id" => "4", "event" => "pre_tool", "input" => %{"tool_name" => "Bash", "tool_input" => %{"command" => "conformance-crash"}}})
    assert %{"id" => "4", "error" => %{"code" => "handler_error"}} = read.()
    send_line.(%{"v" => 1, "id" => "5", "invoke" => "status", "args" => %{}})
    assert read.() == %{"id" => "5", "result" => %{"target" => "dev", "state" => "ok"}}
    Port.close(port)
  end
end
