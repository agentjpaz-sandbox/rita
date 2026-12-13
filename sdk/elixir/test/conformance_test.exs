defmodule Rita.ConformanceTest do
  @moduledoc """
  Replays the shared conformance cases (proto/conformance/cases/*.json) against the Elixir
  conformance plugin, in process. Replies are compared as parsed JSON, not bytes; in an expected
  `error` only `code` is compared, as proto/conformance/run.py does. Without the case files
  (RITA_CONFORMANCE_CASES, or ../../proto/conformance/cases) the test is excluded and reported.
  """
  use ExUnit.Case, async: true
  import ExUnit.CaptureIO
  alias Rita.Json

  @dir System.get_env("RITA_CONFORMANCE_CASES") || Path.expand("../../../proto/conformance/cases", __DIR__)
  @cases if File.dir?(@dir), do: @dir |> Path.join("*.json") |> Path.wildcard() |> Enum.sort(), else: []

  if @cases == [] do
    @tag skip: "no conformance cases found at #{@dir}; set RITA_CONFORMANCE_CASES"
    test "the shared conformance cases" do
      flunk("skipped")
    end
  end

  for path <- @cases do
    @path path
    test "conformance #{Path.basename(path, ".json")}" do
      exchange = Json.decode!(File.read!(@path))["exchange"]

      input =
        Enum.map_join(exchange, "", fn
          %{"send" => msg} -> Json.encode(msg) <> "\n"
          %{"send_raw" => raw} -> raw <> "\n"
          _ -> ""
        end)

      {:ok, dev} = StringIO.open(input)
      capture_io(:stderr, fn -> Rita.Stdio.run(Rita.Conformance, input: dev, output: dev) end)
      {_, out} = StringIO.contents(dev)
      got = out |> String.split("\n", trim: true) |> Enum.map(&Json.decode!/1)
      want = for %{"expect" => e} <- exchange, do: e
      assert length(got) == length(want), "wrote #{length(got)} lines, expected #{length(want)}: #{inspect(got)}"

      for {g, w} <- Enum.zip(got, want) do
        if is_map(w["error"]) do
          assert g["error"]["code"] == w["error"]["code"]
          assert Map.delete(g, "error") === Map.delete(w, "error")
        else
          assert g === w
        end
      end
    end
  end
end
