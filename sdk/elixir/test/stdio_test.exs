Code.require_file("support_plugins.exs", __DIR__)

defmodule Rita.StdioTest do
  use ExUnit.Case, async: true
  import ExUnit.CaptureIO
  alias Rita.Json
  alias TestPlugins.{Broken, Guard}

  # Feed lines to the plugin over an in-memory device; return the decoded lines it wrote.
  defp exchange(module, lines, opts \\ []) do
    input = Enum.map_join(lines, "", fn l -> if(is_binary(l), do: l, else: Json.encode(l)) <> "\n" end)
    serve(module, input, opts)
  end

  defp serve(module, input, opts \\ []) do
    {:ok, dev} = StringIO.open(input)
    capture_io(:stderr, fn -> assert Rita.Stdio.run(module, [input: dev, output: dev] ++ opts) == :ok end)
    {_, out} = StringIO.contents(dev)
    out |> String.split("\n", trim: true) |> Enum.map(&Json.decode!/1)
  end

  defp bash(id, command), do: %{"v" => 1, "id" => id, "event" => "pre_tool", "session" => "s1",
                                "input" => %{"tool_name" => "Bash", "tool_input" => %{"command" => command}}}

  test "one reply line per request, echoing the id" do
    assert exchange(Guard, [bash("1", "ls"), bash("2", "psql prod"), %{"v" => 1, "event" => "session_end"}]) == [
             %{"id" => "1"},
             %{"id" => "2", "decision" => "deny", "reason" => "Use the read replica.", "rule" => "no-prod-db", "fix" => "psql replica"},
             %{}
           ]
  end

  test "two requests written before the first reply is read are both answered, in order" do
    assert [%{"id" => "a"}, %{"id" => "b"}] = exchange(Guard, [bash("a", "ls"), bash("b", "ls")])
  end

  test "a malformed line is a bad_request and the plugin keeps serving" do
    replies = exchange(Guard, ["this is not json", "[1,2]", "", bash("8", "ls")])
    assert [%{"error" => %{"code" => "bad_request"}}, %{"error" => %{"code" => "bad_request"}}, %{"id" => "8"}] = replies
  end

  test "an unknown protocol version is refused, and 1.0 is not 1" do
    for v <- [2, 1.0, "1", nil] do
      assert [%{"id" => "7", "error" => %{"code" => "unsupported_version"}}] =
               exchange(Guard, [%{"v" => v, "id" => "7", "event" => "prompt", "input" => %{"prompt" => "x"}}])
    end
  end

  test "end of input in the middle of a line ends cleanly" do
    assert [%{"id" => "1"}, %{"error" => %{"code" => "bad_request"}}] = serve(Guard, Json.encode(bash("1", "ls")) <> "\n{\"v\":1,\"id\"")
    assert serve(Guard, "") == []
  end

  test "a handler that raises, exits, throws or is killed costs one error reply; the plugin survives" do
    replies = exchange(Broken, [bash("1", "raise"), bash("2", "exit"), bash("3", "throw"), bash("4", "kill"), bash("5", "junk"), bash("6", "ls")])
    assert Enum.map(Enum.take(replies, 5), & &1["error"]["code"]) == List.duplicate("handler_error", 5)
    assert Enum.map(replies, & &1["id"]) == ~w(1 2 3 4 5 6)
    assert List.last(replies) == %{"id" => "6"}
    assert hd(replies)["error"]["message"] =~ "boom"
  end

  test "a handler past its deadline is killed and answered as an error" do
    started = System.monotonic_time(:millisecond)
    replies = exchange(Broken, [bash("1", "sleep"), bash("2", "ls")], deadline_ms: 100)
    assert [%{"id" => "1", "error" => %{"code" => "handler_error", "message" => message}}, %{"id" => "2"}] = replies
    assert message =~ "deadline"
    assert System.monotonic_time(:millisecond) - started < 3_000
  end

  test "an api call writes one request line and reads one reply line; ids count from a1 in each request" do
    lines = [
      %{"v" => 1, "id" => "1", "event" => "session_start", "input" => %{}},
      %{"api_reply" => "a1", "ok" => true, "value" => "hello"},
      %{"v" => 1, "id" => "2", "event" => "session_start", "input" => %{}},
      %{"api_reply" => "a1", "ok" => true, "value" => "again"}
    ]

    assert exchange(Guard, lines) == [
             %{"api" => "config.get", "id" => "a1", "args" => %{"key" => "greeting"}},
             %{"id" => "1", "context" => "greeting=hello"},
             %{"api" => "config.get", "id" => "a1", "args" => %{"key" => "greeting"}},
             %{"id" => "2", "context" => "greeting=again"}
           ]
  end

  test "a refused api call raises in the handler; a mismatched reply id is an error" do
    lines = [
      %{"v" => 1, "id" => "1", "event" => "post_tool", "input" => %{}},
      %{"api_reply" => "a1", "ok" => false, "error" => %{"code" => "capability_denied", "message" => "store is off", "fix" => "store = true"}},
      %{"v" => 1, "id" => "2", "event" => "post_tool", "input" => %{}},
      %{"api_reply" => "zz", "ok" => true, "value" => 1}
    ]

    assert [_, %{"id" => "1", "error" => %{"code" => "handler_error", "message" => m1}}, _, %{"id" => "2", "error" => %{"message" => m2}}] =
             exchange(Broken, lines)

    assert m1 =~ "capability_denied"
    assert m2 =~ "bad_reply"
  end

  test "invoke: a result, an action's own error, an unknown action, a crash" do
    replies =
      exchange(Broken, [
        %{"v" => 1, "id" => "1", "invoke" => "fail", "args" => %{}},
        %{"v" => 1, "id" => "2", "invoke" => "destroy"},
        %{"v" => 1, "id" => "3", "invoke" => "crash", "args" => %{}}
      ])

    assert Enum.map(replies, & &1["error"]["code"]) == ["no_luck", "unknown_action", "handler_error"]
    assert exchange(Guard, [%{"v" => 1, "id" => "9", "invoke" => "status", "args" => %{}}]) == [%{"id" => "9", "result" => %{"state" => "ok"}}]
  end

  test "non-ASCII, escapes and a one megabyte input on one line" do
    big = String.duplicate("é😀x", 150_000)
    assert byte_size(big) > 1_000_000
    request = %{"v" => 1, "id" => "1", "event" => "prompt", "input" => %{"prompt" => "echo", "text" => big}}
    assert [%{"id" => "1", "context" => ^big}] = exchange(Guard, [request])
    escaped = "{\"v\":1,\"id\":\"2\",\"event\":\"prompt\",\"input\":{\"prompt\":\"echo\",\"text\":\"\\u00e9\\ud83d\\ude00\"}}"
    assert [%{"context" => "é😀"}] = exchange(Guard, [escaped])
  end

  test "it can sit under a supervisor and ends normally when the input closes" do
    {:ok, dev} = StringIO.open(Json.encode(bash("1", "ls")) <> "\n")
    {:ok, sup} = Supervisor.start_link([{Rita.Stdio, module: Guard, input: dev, output: dev}], strategy: :one_for_one)
    [{_, pid, _, _}] = Supervisor.which_children(sup)
    ref = is_pid(pid) && Process.monitor(pid)
    if ref, do: assert_receive({:DOWN, ^ref, _, _, _}, 2_000)
    assert {_, ~s({"id":"1"}\n)} = StringIO.contents(dev)
    Supervisor.stop(sup)
  end
end
