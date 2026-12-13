defmodule Rita.Api do
  @moduledoc """
  Callbacks into the core, valid inside a handler or an action. Under `Rita.Stdio` each call
  writes one request line and reads one reply line on the same pipes; under `Rita.simulate` a
  stub answers. A plugin never reads config, files or the environment for these itself.
  """

  defmodule Error do
    @moduledoc "An api callback the core refused. `fix` says what to change."
    defexception [:code, :message, :fix]

    @impl true
    def message(%{code: code, message: message}), do: "#{code}: #{message}"
  end

  @key :rita_api_transport

  @doc "Call any verb. Returns the value or raises `Rita.Api.Error`."
  def call(verb, args \\ %{}) do
    case Process.get(@key) do
      nil ->
        raise Error, code: "unavailable", message: "api calls work inside a handler, under Rita.Stdio or Rita.simulate"

      transport ->
        case transport.(verb, args) do
          {:ok, value} -> value
          {:error, %{} = e} -> raise Error, code: e["code"] || "error", message: e["message"] || "", fix: e["fix"]
        end
    end
  end

  @doc "One key of this plugin's own `[config.<name>]` section, or the whole section; `nil` when unset."
  def config(key \\ nil) do
    call("config.get", if(key, do: %{"key" => to_string(key)}, else: %{}))
  rescue
    Error -> nil
  end

  @doc "A well-known path: `state`, `plugin` or `cwd`."
  def path(name), do: call("paths.get", %{"name" => to_string(name)})

  @doc "A handle (`secret://name`) for a secret declared in plugin.toml. The value stays in the core."
  def secret(name), do: call("secrets.handle", %{"name" => name})["handle"]

  @doc "The value behind a handle, at the point of use. Every reveal is audited by name."
  def reveal(handle), do: call("secrets.reveal", %{"handle" => handle})

  @doc "Sign bytes with a declared ed25519 key; the core signs and the key never leaves it. Returns `key_id`, `public_key_hex`, `signature_hex`."
  def sign(handle, data), do: call("secrets.sign", %{"handle" => handle, "data_hex" => Base.encode16(data, case: :lower)})

  @doc "The public half of a declared signing key, for verifiers: `key_id`, `public_key_hex`."
  def public_key(handle), do: call("secrets.public_key", %{"handle" => handle})

  @doc "Tokens of the masking scheme for `{kind, value}` pairs, made in the core under the `mask-key` secret (else this plugin's `salt`), within each scope in turn. The key never leaves the core."
  def mask_tokens(values, scope \\ []) do
    values = Enum.map(values, fn {k, v} -> %{"kind" => k, "value" => v} end)
    call("mask.tokens", %{"values" => values, "scope" => List.wrap(scope)})["tokens"]
  end

  @doc "Record one model call; the core prices it. Options: `:input_tokens`, `:output_tokens`, `:purpose`."
  def meter(model, opts \\ []) do
    call("meter.record", %{
      "model" => model,
      "input_tokens" => Keyword.get(opts, :input_tokens, 0),
      "output_tokens" => Keyword.get(opts, :output_tokens, 0),
      "purpose" => Keyword.get(opts, :purpose, "")
    })
  end

  def store_get(key), do: call("store.get", %{"key" => key})
  def store_put(key, value), do: call("store.put", %{"key" => key, "value" => value})
  def store_list(prefix \\ ""), do: call("store.list", %{"prefix" => prefix})
  def store_delete(key), do: call("store.delete", %{"key" => key})

  @doc false
  def with_transport(transport, fun) do
    previous = Process.put(@key, transport)

    try do
      fun.()
    after
      if previous, do: Process.put(@key, previous), else: Process.delete(@key)
    end
  end

  @doc false
  def with_stub(config, fun) do
    store_key = {__MODULE__, :stub_store}
    Process.put(store_key, %{})

    transport = fn verb, args ->
      store = Process.get(store_key)

      case verb do
        "config.get" ->
          {:ok, if(Map.has_key?(args, "key"), do: lookup(config, args["key"]), else: config)}

        "store.get" ->
          {:ok, Map.get(store, args["key"])}

        "store.put" ->
          Process.put(store_key, Map.put(store, args["key"], args["value"]))
          {:ok, nil}

        "store.delete" ->
          Process.put(store_key, Map.delete(store, args["key"]))
          {:ok, nil}

        "store.list" ->
          prefix = Map.get(args, "prefix", "")
          rows = for {k, v} <- Enum.sort(store), String.starts_with?(k, prefix), do: %{"key" => k, "value" => v}
          {:ok, rows}

        "paths.get" ->
          {:ok, ""}

        _ ->
          {:error, %{"code" => "unavailable", "message" => "#{verb} is not available in simulate"}}
      end
    end

    try do
      with_transport(transport, fun)
    after
      Process.delete(store_key)
    end
  end

  defp lookup(config, key) do
    case Map.fetch(config, key) do
      {:ok, value} -> value
      :error -> Enum.find_value(config, fn {k, v} -> if is_atom(k) and Atom.to_string(k) == key, do: v end)
    end
  end
end
