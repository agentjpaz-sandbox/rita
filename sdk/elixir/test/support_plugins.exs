defmodule TestPlugins.Guard do
  use Rita.Plugin

  on :pre_tool, fn event ->
    if String.contains?(Rita.Event.command(event), "psql prod") do
      Rita.deny("Use the read replica.", rule: "no-prod-db", fix: "psql replica")
    end
  end

  action "status", fn _args -> %{"state" => "ok"} end

  # A second handler for the same event, written after an action: the first answer still wins.
  on "pre-tool", fn event ->
    if Rita.Event.tool_name(event) == "Write", do: Rita.context("second handler")
  end

  on :pre_tool, fn event ->
    if Rita.Event.tool_name(event) == "Write", do: Rita.context("third handler, never reached")
  end

  on :session_start, fn _ -> Rita.context("greeting=#{Rita.Api.config("greeting")}") end
  on :prompt, fn event -> if Rita.Event.prompt(event) == "echo", do: Rita.context(event.input["text"]) end
  on :session_end, fn _ -> Rita.none() end
end

defmodule TestPlugins.Broken do
  use Rita.Plugin

  on :pre_tool, fn event ->
    case Rita.Event.command(event) do
      "raise" -> raise "boom"
      "exit" -> exit(:gone)
      "throw" -> throw(:ball)
      "kill" -> Process.exit(self(), :kill)
      "sleep" -> Process.sleep(5_000)
      "junk" -> "not a reply"
      _ -> nil
    end
  end

  on :session_start, fn _ -> Rita.deny("a session start cannot be denied") end
  on :post_tool, fn _ -> Rita.context("store=#{inspect(Rita.Api.store_get("k"))}") end

  action "fail", fn _ -> raise Rita.ActionError, code: "no_luck", message: "it failed" end
  action "crash", fn _ -> raise "action boom" end
end
