defmodule Rita do
  @moduledoc """
  Write rita plugins in Elixir. No dependencies.

  A plugin is a program that speaks wire protocol v1 (`proto/README.md`): one JSON object per
  line on stdin and stdout. This SDK is a thin wrapper over that protocol.

      defmodule NoProdDb do
        use Rita.Plugin

        on :pre_tool, fn event ->
          if String.contains?(Rita.Event.command(event), "psql prod") do
            Rita.deny("Use the read replica.", rule: "no-prod-db", fix: "psql replica")
          end
        end

        on :session_start, fn _event -> Rita.context("The guard is on.") end

        action "status", fn _args -> %{"state" => "ok"} end
      end

      Rita.Stdio.run(NoProdDb)

  A handler returns `Rita.deny/2`, `Rita.context/1`, `Rita.route/2` or `nil` for no opinion; the
  first handler with an answer wins. Settings, secrets, metering and storage come from the core
  through `Rita.Api`, never from the environment. Test a handler with no process and no daemon:
  `Rita.simulate(NoProdDb, :pre_tool, %{...})`.
  """

  @protocol 1
  @events ~w(session_start prompt pre_tool post_tool session_end)
  @deniable ~w(prompt pre_tool)

  def protocol, do: @protocol
  def events, do: @events

  defmodule Event do
    @moduledoc "One event from the core."
    defstruct name: "", input: %{}, session: "", decision: nil

    def tool_name(%__MODULE__{input: input}), do: to_string(Map.get(input, "tool_name") || "")
    def tool_input(%__MODULE__{input: input}), do: Map.get(input, "tool_input") || %{}

    @doc "The Bash command, or \"\" for other tools."
    def command(%__MODULE__{} = e) do
      if tool_name(e) == "Bash", do: to_string(Map.get(tool_input(e), "command", "")), else: ""
    end

    def prompt(%__MODULE__{input: input}), do: to_string(Map.get(input, "prompt", ""))
    def cwd(%__MODULE__{input: input}), do: to_string(Map.get(input, "cwd", ""))
  end

  defmodule ActionError do
    @moduledoc "Raise from an action to return a structured error instead of a result."
    defexception [:code, :message]

    @impl true
    def exception(opts) do
      %__MODULE__{code: to_string(Keyword.fetch!(opts, :code)), message: Keyword.get(opts, :message, "")}
    end
  end

  @doc "The canonical event name for an atom or string; dashes are accepted. Raises on an unknown event."
  def event_name!(event) do
    name = event |> to_string() |> String.replace("-", "_")

    if name in @events,
      do: name,
      else: raise(ArgumentError, "unknown event #{inspect(event)}; one of #{Enum.join(@events, ", ")}")
  end

  @doc """
  Deny the call. Options: `:rule` (the rule id), `:grant` (a grant the operator may issue to lift
  it), `:fix` (what to do instead). Only `prompt` and `pre_tool` can be denied.
  """
  def deny(reason, opts \\ []) when is_binary(reason) do
    Enum.reduce([:rule, :grant, :fix], %{"decision" => "deny", "reason" => reason}, fn key, acc ->
      case Keyword.get(opts, key) do
        nil -> acc
        value -> Map.put(acc, Atom.to_string(key), value)
      end
    end)
  end

  @doc "Add text to the agent's context."
  def context(text) when is_binary(text), do: %{"context" => text}

  @doc "A router's answer: a decision/v1 record. Options become fields (`kind:`, `reason:`, `confidence:`, `layer:`)."
  def route(route, opts \\ []) when is_binary(route) do
    record = Enum.reduce(opts, %{"v" => 1, "route" => route}, fn {k, v}, acc -> Map.put(acc, to_string(k), v) end)
    %{"route" => record}
  end

  @doc "No opinion."
  def none, do: %{}

  @doc """
  Run `module`'s handlers on one event, as the core would, in this process. `Rita.Api` calls are
  answered by a stub: `config:` (a map) and an in-memory store. Options: `:config`, `:decision`,
  `:session`. Returns the reply map (`%{}` for no opinion). A handler's exception is raised.
  """
  def simulate(module, event, input \\ %{}, opts \\ []) do
    Rita.Api.with_stub(Keyword.get(opts, :config, %{}), fn ->
      answer(module, %Event{
        name: event_name!(event),
        input: input,
        session: Keyword.get(opts, :session, "simulate"),
        decision: Keyword.get(opts, :decision)
      })
    end)
  end

  @doc "Run one action as the core would, in this process. Returns `%{\"result\" => ...}` or `%{\"error\" => ...}`."
  def simulate_invoke(module, action, args \\ %{}, opts \\ []) do
    Rita.Api.with_stub(Keyword.get(opts, :config, %{}), fn -> invoke(module, action, args) end)
  end

  @doc false
  def answer(module, %Event{name: name} = event) do
    module.__rita_handlers__()
    |> Enum.filter(fn {handler_event, _} -> handler_event == name end)
    |> Enum.find_value(%{}, fn {_, index} ->
      case module.__rita_handler__(index).(event) do
        nil -> nil
        reply when reply == %{} -> nil
        %{"decision" => "deny"} when name not in @deniable -> raise ArgumentError, "#{name} cannot be denied"
        reply when is_map(reply) and not is_struct(reply) -> reply
        other -> raise ArgumentError, "a handler returned #{inspect(other)}; return Rita.deny, Rita.context, Rita.route or nil"
      end
    end)
  end

  @doc false
  def invoke(module, action, args) do
    case Enum.find(module.__rita_actions__(), fn {name, _} -> name == action end) do
      nil ->
        %{"error" => %{"code" => "unknown_action", "message" => "this plugin has no action #{inspect(action)}"}}

      {_, index} ->
        try do
          %{"result" => module.__rita_action__(index).(args || %{})}
        rescue
          e in ActionError -> %{"error" => %{"code" => e.code, "message" => e.message}}
        end
    end
  end
end
