defmodule Rita.Stdio do
  @moduledoc """
  Serve a plugin on stdin and stdout: one JSON object per line in, exactly one reply line per
  request out, until stdin closes. stderr is for logs.

      Rita.Stdio.run(MyPlugin)

  Each request is answered in its own monitored process, so a handler that raises, exits or runs
  past its deadline costs one error reply and the plugin keeps serving. Options:

  - `:deadline_ms`: how long one request may take (default `:infinity`; the core enforces the
    manifest's deadline anyway).
  - `:input`, `:output`: IO devices (default `:stdio`), for tests.

  For a long-running plugin with other processes of its own, put `{Rita.Stdio, module: MyPlugin}`
  in the plugin's supervision tree; the child ends normally when stdin closes.
  """

  @doc false
  def child_spec(opts) do
    %{id: __MODULE__, start: {__MODULE__, :start_link, [opts]}, restart: :temporary, type: :worker}
  end

  @doc false
  def start_link(opts) do
    {module, opts} = Keyword.pop!(opts, :module)
    Task.start_link(fn -> run(module, opts) end)
  end

  @spec run(module, keyword) :: :ok
  def run(module, opts \\ []) do
    input = Keyword.get(opts, :input, :stdio)
    output = Keyword.get(opts, :output, :stdio)
    deadline = Keyword.get(opts, :deadline_ms, :infinity)
    # Bytes in, bytes out: without this the standard device re-encodes what it reads.
    if input == :stdio, do: :io.setopts(:standard_io, binary: true, encoding: :latin1)
    loop(module, input, output, deadline)
  end

  defp loop(module, input, output, deadline) do
    case IO.binread(input, :line) do
      :eof ->
        :ok

      {:error, _} ->
        :ok

      line ->
        if String.trim(line) != "" do
          reply = handle_line(module, line, input, output, deadline)
          IO.binwrite(output, [Rita.Json.encode(reply), ?\n])
        end

        loop(module, input, output, deadline)
    end
  end

  defp handle_line(module, line, input, output, deadline) do
    case Rita.Json.decode(line) do
      {:ok, %{} = msg} ->
        reply = isolated(fn -> dispatch(module, msg, input, output) end, deadline)
        if Map.has_key?(msg, "id"), do: Map.put(reply, "id", msg["id"]), else: reply

      {:ok, _} ->
        error("bad_request", "the line is not a JSON object")

      {:error, message} ->
        error("bad_request", message)
    end
  end

  defp dispatch(module, msg, input, output) do
    cond do
      msg["v"] !== Rita.protocol() ->
        error("unsupported_version", "this plugin speaks protocol #{Rita.protocol()}")

      Map.has_key?(msg, "invoke") ->
        Rita.Api.with_transport(transport(input, output), fn -> Rita.invoke(module, msg["invoke"], msg["args"]) end)

      true ->
        event = %Rita.Event{
          name: to_string(msg["event"] || ""),
          input: msg["input"] || %{},
          session: to_string(msg["session"] || ""),
          decision: msg["decision"]
        }

        Rita.Api.with_transport(transport(input, output), fn -> Rita.answer(module, event) end)
    end
  end

  # Call ids count a1, a2, ... within one request.
  defp transport(input, output) do
    fn verb, args ->
      n = Process.get(:rita_api_calls, 0) + 1
      Process.put(:rita_api_calls, n)
      id = "a#{n}"
      IO.binwrite(output, [Rita.Json.encode(%{"api" => verb, "id" => id, "args" => args}), ?\n])

      with line when is_binary(line) <- IO.binread(input, :line),
           {:ok, %{"api_reply" => ^id} = reply} <- Rita.Json.decode(line) do
        if reply["ok"] == true, do: {:ok, reply["value"]}, else: {:error, reply["error"] || %{}}
      else
        _ -> {:error, %{"code" => "bad_reply", "message" => "the api reply is missing or its id does not match"}}
      end
    end
  end

  # Run `fun` in its own process. Whatever happens there, the caller gets a reply map.
  defp isolated(fun, deadline) do
    {pid, ref} =
      spawn_monitor(fn ->
        result =
          try do
            {:ok, fun.()}
          rescue
            e -> {:raised, Exception.format(:error, e, __STACKTRACE__), "#{inspect(e.__struct__)}: #{Exception.message(e)}"}
          catch
            kind, reason -> {:raised, Exception.format(kind, reason, __STACKTRACE__), "#{kind}: #{inspect(reason)}"}
          end

        exit({:rita_reply, result})
      end)

    receive do
      {:DOWN, ^ref, :process, ^pid, {:rita_reply, {:ok, reply}}} when is_map(reply) ->
        reply

      {:DOWN, ^ref, :process, ^pid, {:rita_reply, {:raised, log, message}}} ->
        IO.puts(:stderr, "rita_sdk: " <> log)
        error("handler_error", message)

      {:DOWN, ^ref, :process, ^pid, reason} ->
        IO.puts(:stderr, "rita_sdk: the handler process died: #{inspect(reason)}")
        error("handler_error", "the handler process died")
    after
      deadline ->
        Process.exit(pid, :kill)

        receive do
          {:DOWN, ^ref, :process, ^pid, _} -> :ok
        end

        IO.puts(:stderr, "rita_sdk: the handler ran past #{deadline} ms")
        error("handler_error", "the handler ran past its deadline")
    end
  end

  defp error(code, message), do: %{"error" => %{"code" => code, "message" => message}}
end
