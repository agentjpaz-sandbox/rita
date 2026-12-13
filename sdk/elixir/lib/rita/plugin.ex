defmodule Rita.Plugin do
  @moduledoc """
  `use Rita.Plugin` gives a module `on/2` and `action/2`.

      on :pre_tool, fn event -> ... end       # one of Rita.events(); an unknown name fails the build
      action "status", fn args -> ... end     # declare it under [actions] in plugin.toml

  Handlers run in the order they are written; the first with an answer wins.
  """

  defmacro __using__(_opts) do
    quote do
      import Rita.Plugin, only: [on: 2, action: 2]
      Module.register_attribute(__MODULE__, :rita_handlers, accumulate: true)
      Module.register_attribute(__MODULE__, :rita_actions, accumulate: true)
      @before_compile Rita.Plugin
    end
  end

  @doc "Register a handler for an event. The event must be a literal atom or string."
  defmacro on(event, fun) do
    unless is_atom(event) or is_binary(event) do
      raise CompileError, file: __CALLER__.file, line: __CALLER__.line, description: "on/2 takes a literal event name"
    end

    name =
      try do
        Rita.event_name!(event)
      rescue
        e in ArgumentError ->
          reraise CompileError, [file: __CALLER__.file, line: __CALLER__.line, description: e.message], __STACKTRACE__
      end

    index = :erlang.unique_integer([:positive, :monotonic])

    quote do
      @rita_handlers {unquote(name), unquote(index)}
      @doc false
      def unquote(:"__rita_handler_#{index}__")(), do: unquote(fun)
    end
  end

  @doc "Register an action the core or the CLI can invoke by name."
  defmacro action(name, fun) do
    unless is_binary(name) or is_atom(name) do
      raise CompileError, file: __CALLER__.file, line: __CALLER__.line, description: "action/2 takes a literal name"
    end

    index = :erlang.unique_integer([:positive, :monotonic])

    quote do
      @rita_actions {unquote(to_string(name)), unquote(index)}
      @doc false
      def unquote(:"__rita_action_#{index}__")(), do: unquote(fun)
    end
  end

  defmacro __before_compile__(env) do
    handlers = env.module |> Module.get_attribute(:rita_handlers) |> Enum.reverse()
    actions = env.module |> Module.get_attribute(:rita_actions) |> Enum.reverse()

    handler_clauses =
      for {_, index} <- handlers do
        quote do: def(__rita_handler__(unquote(index)), do: unquote(:"__rita_handler_#{index}__")())
      end

    action_clauses =
      for {_, index} <- actions do
        quote do: def(__rita_action__(unquote(index)), do: unquote(:"__rita_action_#{index}__")())
      end

    quote do
      unquote_splicing(handler_clauses)
      unquote_splicing(action_clauses)
      @doc false
      def __rita_handlers__, do: unquote(Macro.escape(handlers))
      @doc false
      def __rita_actions__, do: unquote(Macro.escape(actions))
    end
  end

  @doc "The events a plugin module subscribes to, in protocol order: what `[capabilities] events` must list."
  def subscribed_events(module) do
    used = module.__rita_handlers__() |> Enum.map(&elem(&1, 0)) |> MapSet.new()
    Enum.filter(Rita.events(), &MapSet.member?(used, &1))
  end

  @doc "The action names a plugin module defines: what `[actions]` must list."
  def action_names(module), do: module.__rita_actions__() |> Enum.map(&elem(&1, 0))
end
