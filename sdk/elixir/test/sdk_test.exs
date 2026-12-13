Code.require_file("support_plugins.exs", __DIR__)

defmodule Rita.SdkTest do
  use ExUnit.Case, async: true
  alias TestPlugins.{Broken, Guard}

  describe "on, deny, context" do
    test "deny carries the reason and the options" do
      reply = Rita.simulate(Guard, :pre_tool, %{"tool_name" => "Bash", "tool_input" => %{"command" => "psql prod -c x"}})
      assert reply == %{"decision" => "deny", "reason" => "Use the read replica.", "rule" => "no-prod-db", "fix" => "psql replica"}
      assert Rita.deny("no", grant: "deploy") == %{"decision" => "deny", "reason" => "no", "grant" => "deploy"}
    end

    test "no opinion is an empty map" do
      assert Rita.simulate(Guard, :pre_tool, %{"tool_name" => "Bash", "tool_input" => %{"command" => "ls"}}) == %{}
      assert Rita.simulate(Guard, :session_end, %{"reason" => "exit"}) == %{}
      assert Rita.simulate(Guard, :post_tool, %{}) == %{}
      assert Rita.none() == %{}
    end

    test "handlers run in order and the first answer wins" do
      assert Rita.simulate(Guard, "pre-tool", %{"tool_name" => "Write", "tool_input" => %{}}) == %{"context" => "second handler"}
    end

    test "route builds a decision/v1 record" do
      assert Rita.route("fast", kind: "build", confidence: 0.75) ==
               %{"route" => %{"v" => 1, "route" => "fast", "kind" => "build", "confidence" => 0.75}}
    end

    test "an unknown event fails the build of the plugin module" do
      code = """
      defmodule TestPlugins.Typo do
        use Rita.Plugin
        on :pre_tol, fn _ -> nil end
      end
      """

      error = assert_raise CompileError, fn -> Code.compile_string(code) end
      assert error.description =~ "unknown event"
      assert_raise ArgumentError, fn -> Rita.simulate(Guard, :pre_tol, %{}) end
    end

    test "a deny on an event that cannot be denied is an error, and so is a reply that is not a reply" do
      assert_raise ArgumentError, ~r/cannot be denied/, fn -> Rita.simulate(Broken, :session_start, %{}) end

      assert_raise ArgumentError, ~r/returned/, fn ->
        Rita.simulate(Broken, :pre_tool, %{"tool_name" => "Bash", "tool_input" => %{"command" => "junk"}})
      end
    end

    test "the manifest helpers list what the module registers" do
      assert Rita.Plugin.subscribed_events(Guard) == ~w(session_start prompt pre_tool session_end)
      assert Rita.Plugin.action_names(Guard) == ["status"]
      assert Rita.Plugin.action_names(Broken) == ["fail", "crash"]
    end
  end

  describe "api and simulate" do
    test "simulate answers api calls from a stub, with no process and no pipes" do
      assert Rita.simulate(Guard, :session_start, %{}, config: %{"greeting" => "hello"}) == %{"context" => "greeting=hello"}
      assert Rita.simulate(Guard, :session_start, %{}, config: %{greeting: "hi"}) == %{"context" => "greeting=hi"}
      assert Rita.simulate(Guard, :session_start, %{}) == %{"context" => "greeting="}
    end

    test "the stub store lives for one simulate" do
      reply =
        Rita.Api.with_stub(%{}, fn ->
          Rita.Api.store_put("k", %{"n" => 1})
          Rita.Api.store_put("other", 2)
          {Rita.Api.store_get("k"), Rita.Api.store_list("k"), Rita.Api.store_get("missing")}
        end)

      assert reply == {%{"n" => 1}, [%{"key" => "k", "value" => %{"n" => 1}}], nil}
      assert Rita.simulate(Broken, :post_tool, %{}) == %{"context" => "store=nil"}
    end

    test "an api call outside a handler, or one the stub lacks, raises" do
      assert_raise Rita.Api.Error, ~r/unavailable/, fn -> Rita.Api.store_get("k") end
      assert_raise Rita.Api.Error, fn -> Rita.Api.with_stub(%{}, fn -> Rita.Api.secret("x") end) end
      assert Rita.Api.config("anything") == nil
    end

    test "simulate_invoke returns a result or a structured error" do
      assert Rita.simulate_invoke(Guard, "status") == %{"result" => %{"state" => "ok"}}
      assert Rita.simulate_invoke(Guard, "destroy")["error"]["code"] == "unknown_action"
      assert Rita.simulate_invoke(Broken, "fail") == %{"error" => %{"code" => "no_luck", "message" => "it failed"}}
    end
  end
end
