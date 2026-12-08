# FAS+ Standard Library Reference

Everything here is implemented in FAS+ itself, in `stdlib/std/*.fas`, and is
importable with `import std.<name>`. The module name is the last segment:

```fas
import std.string
string.pad_start("7", 3, "0")   // "007"
```

Generated HTML for every public item is in `docs/api/` (`fas doc stdlib`).

---

## `std.core`

List algorithms and generic helpers.

| Function | Signature | Notes |
| --- | --- | --- |
| `min` | `<T>(a: T, b: T) -> T` | |
| `max` | `<T>(a: T, b: T) -> T` | |
| `clamp` | `<T>(value: T, low: T, high: T) -> T` | |
| `map_list` | `<T, U>([T], function(T) -> U) -> [U]` | |
| `filter_list` | `<T>([T], function(T) -> Bool) -> [T]` | |
| `for_each` | `<T>([T], function(T))` | |
| `any_of` / `all_of` | `<T>([T], function(T) -> Bool) -> Bool` | |
| `reduce_list` | `<T, U>([T], U, function(U, T) -> U) -> U` | |
| `sum` | `([Int]) -> Int` | |
| `swap` | `<T>((T, T)) -> (T, T)` | |
| `repeat` | `(Int, function(Int))` | calls `body(index)` |

## `std.math`

Constants: `PI`, `E`, `SQRT_2`.

`abs`, `sqrt`, `pow`, `sin`, `cos`, `tan`, `atan2`, `ln`, `log10`, `exp`,
`floor`, `ceil`, `round`, `modulo` all take and return `Float`.

Integer helpers: `gcd`, `lcm`, `is_prime`, `int_pow`. Statistics: `mean`,
`lerp`, `remap`.

```fas
math.to_degrees(math.PI)        // 180.0
math.is_prime(13)               // true
math.remap(5.0, 0.0, 10.0, 0.0, 100.0)  // 50.0
```

## `std.string`

`repeat`, `join`, `pad_start`, `pad_end`, `capitalize`, `title_case`, `reverse`,
`count_occurrences`, `trim`, `split_lines`, `is_numeric`.

```fas
string.join(["a", "b"], "-")     // "a-b"
string.pad_start("7", 3, "0")    // "007"
```

## `std.collections`

Generic `Stack<T>` and `Queue<T>`, plus algorithms:

| Function | Signature |
| --- | --- |
| `unique` | `<T>([T]) -> [T]` |
| `chunk` | `<T>([T], Int) -> [[T]]` |
| `zip` | `<T, U>([T], [U]) -> [(T, U)]` |
| `group_by` | `<T, K>([T], function(T) -> K) -> Map<K, [T]>` |
| `counts` | `<T>([T]) -> Map<T, Int>` |
| `copy`, `reversed`, `flatten` | list helpers |
| `merge` | `<K, V>(Map, Map) -> Map` |

```fas
let stack = collections.Stack<Int>.new()
stack.push(1)
stack.peek()            // Some(1)
stack.pop()             // Some(1)
stack.pop()             // None

let queue = collections.Queue<Int>.new()
queue.enqueue(1)
queue.dequeue()         // Some(1)
```

## `std.io`

`print_line`, `write`, `error_line`, `read_line`, `prompt`, `read_int`,
`read_float`, `newline`, `print_lines`. The `print` builtin is usually enough;
this module is for programs that want explicit stream control.

## `std.fs`

All fallible operations return `Result<T, String>`.

| Function | Signature |
| --- | --- |
| `read_text` | `(String) -> Result<String, String>` |
| `write_text`, `append_text` | `(String, String) -> Result<Unit, String>` |
| `read_lines`, `write_lines` | line-oriented variants |
| `remove` | `(String) -> Result<Unit, String>` |
| `exists` | `(String) -> Bool` — never fails |
| `list_dir` | `(String) -> Result<[String], String>` |
| `join` | `([String]) -> String` |
| `parent`, `file_name`, `extension` | pure path helpers |

```fas
let text = fs.read_text("notes.txt").unwrap_or("")
fs.write_lines("out.txt", ["a", "b"]).unwrap()
```

## `std.json`

| Function | Signature |
| --- | --- |
| `encode` | `(Any) -> String` |
| `encode_pretty` | `(Any) -> String` |
| `decode` | `(String) -> Result<Any, String>` |
| `field` | `(Any, String) -> Option<Any>` |
| `int_field` | `(Any, String) -> Int` |
| `string_field` | `(Any, String) -> String` |

```fas
let doc = json.decode("{\"name\":\"FAS+\"}").unwrap()
json.string_field(doc, "name")   // "FAS+"
```

## `std.encoding`

`to_hex`, `to_hex_upper`, `from_hex`, `to_base64`, `from_base64`,
`byte_length`, `to_bytes`, `from_bytes`. The `from_*` functions return
`Result<String, String>` and reject malformed input.

```fas
encoding.to_base64("hello")     // "aGVsbG8="
encoding.to_hex("hi")           // "6869"
```

## `std.crypto`

| Function | Signature | Notes |
| --- | --- | --- |
| `sha256` | `(String) -> String` | lowercase hex |
| `md5` | `(String) -> String` | lowercase hex |
| `fingerprint` | `(String) -> String` | first 16 hex chars of SHA-256 |
| `constant_time_equals` | `(String, String) -> Bool` | comparison time independent of position of the difference |

```fas
crypto.sha256("abc")
// "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
```

## `std.time`

| Function | Signature | Notes |
| --- | --- | --- |
| `monotonic_ms` | `() -> Int` | never goes backwards |
| `now_ms` | `() -> Int` | wall clock, milliseconds |
| `epoch_seconds` | `() -> Int` | |
| `unix_seconds` | `() -> Float` | sub-second resolution |
| `sleep` | `(Int)` | milliseconds |
| `measure` | `(function()) -> Int` | elapsed milliseconds |
| `format_duration` | `(Int) -> String` | `"500ms"`, `"1.5s"` |
| `format_long` | `(Int) -> String` | `"1h 2m 5s"` |

```fas
let elapsed = time.measure(() => { time.sleep(10) })
```

## `std.process`

| Function | Signature |
| --- | --- |
| `arguments` | `() -> [String]` — everything after `--` |
| `env` | `(String) -> Option<String>` |
| `env_or` | `(String, String) -> String` |
| `exit` | `(Int)` |
| `abort` | `(String)` |
| `program_name` | `() -> String` |

```bash
./bin/fas run app.fas -- add "write the docs"
```

## `std.async`

| Function | Signature | Notes |
| --- | --- | --- |
| `task` | `(function()) -> Task<Unit>` | |
| `join` | `<T>(Task<T>)` | await and discard |
| `join_all` | `<T>([Task<T>]) -> [T]` | preserves order |
| `parallel_for` | `(Int, function(Int))` | starts one task per index |
| `parallel_map` | `<T, U>([T], function(T) -> U) -> [U]` | preserves order |
| `value_or` | `<T>(Task<T>, T) -> T` | |

```fas
async.parallel_map([1, 2, 3], (n: Int) => n * n)   // [1, 4, 9]
```

## `std.thread`

| Function | Signature | Notes |
| --- | --- | --- |
| `yield_now` | `()` | give up the rest of the time slice |
| `sleep_ms` | `(Int)` | |
| `cpu_count` | `() -> Int` | |
| `current_name` | `() -> String` | |
| `run_load` | `(Int, Int, function()) -> Int` | runs `count` bodies, `parallelism` at a time, returns elapsed ms |

---

## Built-in methods

These exist on values without an import.

### Lists `[T]`

`len`, `is_empty`, `push`, `pop`, `push_all`, `remove_at`, `insert`, `clear`,
`get`, `first`, `last`, `contains`, `index_of`, `map`, `filter`, `reduce`,
`for_each`, `any`, `all`, `find`, `position`, `count`, `sorted`, `reverse`,
`slice`, `take`, `skip`, `enumerate`, `chunks`, `flatten`, `flat_map`, `zip`,
`join`, `sum`, `product`, `min`, `max`, `distinct`, `to_set`, `clone`.

### Maps `{K: V}`

`len`, `is_empty`, `get`, `set`, `contains_key`, `keys`, `values`, `entries`,
`remove`, `clear`, `clone`.

### Sets `{T}`

`len`, `is_empty`, `add`, `contains`, `remove`, `union`, `intersect`,
`difference`, `to_list`.

### Strings `String`

`len`, `is_empty`, `to_upper`, `to_lower`, `trim`, `trim_start`, `trim_end`,
`split`, `lines`, `words`, `chars`, `bytes`, `contains`, `starts_with`,
`ends_with`, `replace`, `substring`, `index_of`, `repeat`, `parse_int`,
`parse_float`, `reverse`, `pad_start`, `pad_end`, `byte_at`, `to_string`,
`clone`.

Indexing a `String` yields a `Char`; compare it with a character literal
(`text[0] == 'a'`) or convert with `string(...)`.

### Numbers

`abs`, `min`, `max`, `clamp`, `to_string`, `is_nan`, `is_infinite`, `floor`,
`ceil`, `round`, `round_to`, `sqrt`, `pow`, `to_int`, `to_float`, `signum`.

### `Option<T>` / `Result<T, E>`

`is_some`, `is_none`, `is_ok`, `is_err`, `unwrap`, `expect`, `unwrap_or`,
`unwrap_or_else`, `map`, `map_error`, `ok`, `error`, `clone`.

### `Char`

`is_digit`, `is_alpha`, `is_alphanumeric`, `is_whitespace`, `is_upper`,
`is_lower`, `to_upper`, `to_lower`, `to_string`, `code`.
