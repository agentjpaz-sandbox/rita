defmodule Mix.Tasks.Rita.Manifest do
  @shortdoc "Print the events and actions a plugin module registers, as plugin.toml lines"
  @moduledoc """
      mix rita.manifest MyPlugin

  Prints the `[capabilities] events` line and one `[actions.<name>]` table per action, from the
  handlers the module registers, so plugin.toml and the code cannot drift.
  """
  use Mix.Task

  @impl true
  def run([name]) do
    Mix.Task.run("compile")
    module = Module.concat([name])
    Code.ensure_loaded!(module)
    events = module |> Rita.Plugin.subscribed_events() |> Enum.map_join(", ", &inspect/1)
    IO.puts("[capabilities]\nevents = [#{events}]")
    for action <- Rita.Plugin.action_names(module), do: IO.puts("\n[actions.#{action}]")
  end

  def run(_), do: Mix.raise("usage: mix rita.manifest <Module>")
end
