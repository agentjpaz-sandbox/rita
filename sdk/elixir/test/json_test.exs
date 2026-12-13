defmodule Rita.JsonTest do
  use ExUnit.Case, async: true
  alias Rita.Json

  test "an integer stays an integer and a float stays a float" do
    assert Json.decode!("1") === 1
    assert Json.decode!("1.0") === 1.0
    assert Json.decode!("-12") === -12
    assert Json.decode!("1e3") === 1000.0
    assert Json.decode!("2.5E-1") === 0.25
    assert Json.encode(1) == "1"
    assert Json.encode(1.0) == "1.0"
    assert Json.encode(0.75) == "0.75"
    assert Json.decode!(Json.encode(%{"v" => 1, "confidence" => 0.75})) === %{"v" => 1, "confidence" => 0.75}
    assert Json.decode!("12345678901234567890") === 12_345_678_901_234_567_890
  end

  test "null is nil and is not a missing key" do
    assert Json.decode!(~s({"a":null})) === %{"a" => nil}
    assert Json.decode!("{}") === %{}
    assert Json.encode(%{"a" => nil}) == ~s({"a":null})
    assert Json.decode!(" [ true , false , null ] ") === [true, false, nil]
  end

  test "strings: escapes, non-ASCII and surrogate pairs" do
    assert Json.decode!("\"a\\\"b\\\\c\\/d\\n\\t\\u00e9\\u20AC\"") == "a\"b\\c/d\n\té€"
    assert Json.decode!("\"\\ud83d\\ude00\"") == "😀"
    assert Json.decode!(~s("né 😀")) == "né 😀"
    assert Json.encode("né 😀\n\"") == "\"n\\u00e9 \\ud83d\\ude00\\n\\\"\""
    assert Json.decode!(Json.encode("né 😀 " <> <<1>>)) == "né 😀 " <> <<1>>
    assert String.printable?(Json.encode("né 😀")) and Json.encode("né 😀") == String.replace(Json.encode("né 😀"), ~r/[^\x00-\x7f]/, "")
  end

  test "output is compact with sorted keys, so equal values give equal bytes" do
    assert Json.encode(%{"b" => [1, %{"z" => 1, "a" => 2}], "a" => "x"}) == ~s({"a":"x","b":[1,{"a":2,"z":1}]})
    assert Json.encode(%{b: 1, a: :ok}) == ~s({"a":"ok","b":1})
    assert Json.encode([]) == "[]"
    assert Json.encode(%{}) == "{}"
  end

  test "nested values round-trip" do
    value = %{"input" => %{"tool_input" => %{"command" => "ls", "n" => [1, 2.5, nil, true]}}, "v" => 1}
    assert Json.decode!(Json.encode(value)) === value
  end

  test "a one megabyte string" do
    big = String.duplicate("x", 1_048_576)
    assert Json.decode!(Json.encode(%{"c" => big}))["c"] == big
  end

  test "malformed input is an error, never a crash" do
    for bad <- ["", "this is not json", "{", ~s({"a":}), ~s({"a" 1}), "[1,]", ~s("abc), "01", "1.", "nul", ~s({"a":1} x),
                "\"\\ud83d\"", "\"\\ude00\"", "\"\\x\"", "\"\\u12G4\"", "\"a\tb\"", "{1:2}", <<?", 0xFF, ?">>] do
      assert {:error, message} = Json.decode(bad), "accepted #{inspect(bad)}"
      assert is_binary(message)
    end

    assert_raise Json.Error, fn -> Json.decode!("{") end
    assert_raise Json.Error, fn -> Json.encode({1, 2}) end
    assert_raise Json.Error, fn -> Json.encode(%{1 => 2}) end
  end
end
