defmodule Rita.Json do
  @moduledoc """
  A small JSON encoder and decoder, so the SDK has no dependency and behaves the same on every
  Elixir and OTP version.

  Decoding: objects become maps with string keys, arrays lists, `null` is `nil`, an integer stays
  an integer and a number with a fraction or exponent becomes a float.

  Encoding: compact, keys sorted, ASCII only (anything else is written as `\\uXXXX`), so the same
  value always gives the same bytes. Atoms other than `nil`, `true` and `false` are written as
  strings; atom keys are accepted.
  """

  defmodule Error do
    defexception [:message]
  end

  # ---- encode ----

  @spec encode(term) :: binary
  def encode(value), do: value |> enc() |> IO.iodata_to_binary()

  defp enc(nil), do: "null"
  defp enc(true), do: "true"
  defp enc(false), do: "false"
  defp enc(v) when is_integer(v), do: Integer.to_string(v)
  defp enc(v) when is_float(v), do: Float.to_string(v)
  defp enc(v) when is_binary(v), do: [?", escape(v), ?"]
  defp enc(v) when is_atom(v), do: enc(Atom.to_string(v))
  defp enc(v) when is_list(v), do: [?[, v |> Enum.map(&enc/1) |> Enum.intersperse(?,), ?]]

  defp enc(v) when is_map(v) and not is_struct(v) do
    pairs =
      v
      |> Enum.map(fn {k, val} -> {key(k), val} end)
      |> Enum.sort_by(&elem(&1, 0))
      |> Enum.map(fn {k, val} -> [?", escape(k), ?", ?:, enc(val)] end)

    [?{, Enum.intersperse(pairs, ?,), ?}]
  end

  defp enc(other), do: raise(Error, message: "cannot encode #{inspect(other)}")

  defp key(k) when is_binary(k), do: k
  defp key(k) when is_atom(k), do: Atom.to_string(k)
  defp key(k), do: raise(Error, message: "an object key must be a string, got #{inspect(k)}")

  defp escape(<<>>), do: []
  defp escape(<<?", rest::binary>>), do: [?\\, ?" | escape(rest)]
  defp escape(<<?\\, rest::binary>>), do: [?\\, ?\\ | escape(rest)]
  defp escape(<<?\n, rest::binary>>), do: [?\\, ?n | escape(rest)]
  defp escape(<<?\r, rest::binary>>), do: [?\\, ?r | escape(rest)]
  defp escape(<<?\t, rest::binary>>), do: [?\\, ?t | escape(rest)]
  defp escape(<<c, rest::binary>>) when c >= 0x20 and c < 0x7F, do: [c | escape(rest)]
  defp escape(<<c::utf8, rest::binary>>) when c < 0x10000, do: [u(c) | escape(rest)]

  defp escape(<<c::utf8, rest::binary>>) do
    c = c - 0x10000
    [u(0xD800 + Bitwise.bsr(c, 10)), u(0xDC00 + Bitwise.band(c, 0x3FF)) | escape(rest)]
  end

  defp escape(_), do: raise(Error, message: "a string is not valid UTF-8")

  defp u(c), do: ["\\u", c |> Integer.to_string(16) |> String.downcase() |> String.pad_leading(4, "0")]

  # ---- decode ----

  @spec decode(binary) :: {:ok, term} | {:error, String.t()}
  def decode(text) when is_binary(text) do
    {value, rest} = value(skip(text))

    case skip(rest) do
      "" -> {:ok, value}
      _ -> {:error, "unexpected text after the value"}
    end
  catch
    {:json, message} -> {:error, message}
  end

  def decode!(text) do
    case decode(text) do
      {:ok, value} -> value
      {:error, message} -> raise Error, message: message
    end
  end

  defp skip(<<c, rest::binary>>) when c in [?\s, ?\t, ?\n, ?\r], do: skip(rest)
  defp skip(rest), do: rest

  defp value(<<"null", rest::binary>>), do: {nil, rest}
  defp value(<<"true", rest::binary>>), do: {true, rest}
  defp value(<<"false", rest::binary>>), do: {false, rest}
  defp value(<<?", rest::binary>>), do: string(rest, [])
  defp value(<<?[, rest::binary>>), do: array(skip(rest), [])
  defp value(<<?{, rest::binary>>), do: object(skip(rest), %{})
  defp value(<<c, _::binary>> = text) when c == ?- or c in ?0..?9, do: number(text)
  defp value(""), do: throw({:json, "unexpected end of input"})
  defp value(_), do: throw({:json, "unexpected character"})

  defp array(<<?], rest::binary>>, []), do: {[], rest}

  defp array(text, acc) do
    {v, rest} = value(text)

    case skip(rest) do
      <<?,, rest::binary>> -> array(skip(rest), [v | acc])
      <<?], rest::binary>> -> {Enum.reverse([v | acc]), rest}
      _ -> throw({:json, "expected , or ] in an array"})
    end
  end

  defp object(<<?}, rest::binary>>, acc) when map_size(acc) == 0, do: {acc, rest}

  defp object(<<?", rest::binary>>, acc) do
    {k, rest} = string(rest, [])

    case skip(rest) do
      <<?:, rest::binary>> ->
        {v, rest} = value(skip(rest))
        acc = Map.put(acc, k, v)

        case skip(rest) do
          <<?,, rest::binary>> -> object(skip(rest), acc)
          <<?}, rest::binary>> -> {acc, rest}
          _ -> throw({:json, "expected , or } in an object"})
        end

      _ ->
        throw({:json, "expected : after an object key"})
    end
  end

  defp object(_, _), do: throw({:json, "expected a string key"})

  defp string(<<?", rest::binary>>, acc), do: {IO.iodata_to_binary(Enum.reverse(acc)), rest}

  defp string(<<?\\, c, rest::binary>>, acc) when c in [?", ?\\, ?/], do: string(rest, [c | acc])
  defp string(<<?\\, ?b, rest::binary>>, acc), do: string(rest, [?\b | acc])
  defp string(<<?\\, ?f, rest::binary>>, acc), do: string(rest, [?\f | acc])
  defp string(<<?\\, ?n, rest::binary>>, acc), do: string(rest, [?\n | acc])
  defp string(<<?\\, ?r, rest::binary>>, acc), do: string(rest, [?\r | acc])
  defp string(<<?\\, ?t, rest::binary>>, acc), do: string(rest, [?\t | acc])

  defp string(<<?\\, ?u, hex::binary-size(4), rest::binary>>, acc) do
    hi = hex4(hex)

    cond do
      hi in 0xD800..0xDBFF ->
        case rest do
          <<?\\, ?u, hex2::binary-size(4), rest2::binary>> ->
            lo = hex4(hex2)
            if lo not in 0xDC00..0xDFFF, do: throw({:json, "a lone surrogate in a string"})
            code = 0x10000 + Bitwise.bsl(hi - 0xD800, 10) + (lo - 0xDC00)
            string(rest2, [<<code::utf8>> | acc])

          _ ->
            throw({:json, "a lone surrogate in a string"})
        end

      hi in 0xDC00..0xDFFF ->
        throw({:json, "a lone surrogate in a string"})

      true ->
        string(rest, [<<hi::utf8>> | acc])
    end
  end

  defp string(<<?\\, _::binary>>, _), do: throw({:json, "a bad escape in a string"})
  defp string(<<c, _::binary>>, _) when c < 0x20, do: throw({:json, "a control character in a string"})
  defp string(<<c::utf8, rest::binary>>, acc), do: string(rest, [<<c::utf8>> | acc])
  defp string(<<>>, _), do: throw({:json, "an unterminated string"})
  defp string(_, _), do: throw({:json, "a string is not valid UTF-8"})

  defp hex4(hex) do
    case Integer.parse(hex, 16) do
      {n, ""} -> n
      _ -> throw({:json, "a bad \\u escape"})
    end
  end

  defp number(text) do
    case Regex.run(~r/\A-?(?:0|[1-9][0-9]*)(\.[0-9]+)?([eE][+-]?[0-9]+)?/, text) do
      [all] ->
        {String.to_integer(all), rest_after(text, all)}

      [all | _] ->
        {to_float(all), rest_after(text, all)}

      nil ->
        throw({:json, "a bad number"})
    end
  end

  defp rest_after(text, all), do: binary_part(text, byte_size(all), byte_size(text) - byte_size(all))

  # "1e3" is valid JSON but not a float literal Erlang reads: give the mantissa a fraction first.
  defp to_float(text) do
    text =
      if String.contains?(text, "."),
        do: text,
        else: Regex.replace(~r/[eE]/, text, ".0e", global: false)

    String.to_float(text)
  rescue
    ArgumentError -> throw({:json, "a number is out of range"})
  end
end
