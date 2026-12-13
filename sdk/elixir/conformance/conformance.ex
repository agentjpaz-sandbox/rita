defmodule Rita.Conformance do
  @moduledoc "The conformance plugin, written with the Elixir SDK. Its behaviour is fixed by proto/README.md."
  use Rita.Plugin

  on :session_start, fn _event -> Rita.context("conformance plugin loaded") end

  on :prompt, fn _event ->
    Rita.route("fast", kind: "build", reason: "rule: conformance", confidence: 0.75, layer: "rule")
  end

  on :pre_tool, fn event ->
    cmd = Rita.Event.command(event)

    cond do
      String.contains?(cmd, "conformance-deny") ->
        Rita.deny("denied by conformance", rule: "conf-deny", fix: "do something else")

      String.contains?(cmd, "conformance-grant") ->
        Rita.deny("needs a grant", rule: "conf-grant", grant: "conf")

      String.contains?(cmd, "conformance-config") ->
        Rita.context("greeting=#{Rita.Api.config("greeting")}")

      String.contains?(cmd, "conformance-secret") ->
        try do
          Rita.context("handle=#{Rita.Api.secret("api-token")}")
        rescue
          e in Rita.Api.Error -> Rita.context("error=#{e.code}")
        end

      String.contains?(cmd, "conformance-sign") ->
        try do
          Rita.context("signed=#{Rita.Api.sign("secret://signing-key", "conformance")["key_id"]}")
        rescue
          e in Rita.Api.Error -> Rita.context("error=#{e.code}")
        end

      String.contains?(cmd, "conformance-mask") ->
        try do
          Rita.context("masked=#{Enum.join(Rita.Api.mask_tokens([{"EMAIL", "User@Example.com"}]), ",")}")
        rescue
          e in Rita.Api.Error -> Rita.context("error=#{e.code}")
        end

      String.contains?(cmd, "conformance-store") ->
        Rita.Api.store_put("k", %{"n" => 1})
        Rita.context("stored=#{Rita.Api.store_get("k")["n"]}")

      String.contains?(cmd, "conformance-meter") ->
        Rita.Api.meter("fast", input_tokens: 1000, output_tokens: 10, purpose: "conformance")
        Rita.context("metered")

      String.contains?(cmd, "conformance-crash") ->
        raise "seeded crash"

      String.contains?(cmd, "conformance-decision") and event.decision != nil ->
        Rita.context("route=#{event.decision["route"]}")

      true ->
        nil
    end
  end

  action "status", fn args ->
    case Map.get(args, "target", "dev") do
      "nowhere" -> raise Rita.ActionError, code: "unknown_target", message: "unknown target 'nowhere'"
      target -> %{"target" => target, "state" => "ok"}
    end
  end
end
