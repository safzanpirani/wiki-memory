//! `json.loads` as wiki.py relies on it: objects keep key order (a repeated key keeps its first
//! position and its last value), integers stay exact (page-cache signatures are nanoseconds),
//! `NaN`/`Infinity` parse, and strings reject raw control characters.

use std::borrow::Cow;

pub enum V<'a> {
    /// null, a float, NaN or ±Infinity: nothing wiki.py reads from these files.
    Scalar,
    /// true or false (MCP tool arguments).
    Bool(bool),
    Int(i128),
    /// Borrowed from the input unless the string holds an escape.
    Str(Cow<'a, str>),
    Arr(Vec<V<'a>>),
    Obj(Vec<(Cow<'a, str>, V<'a>)>),
}

impl<'a> V<'a> {
    pub fn get(&self, key: &str) -> Option<&V<'a>> {
        match self {
            V::Obj(items) => items.iter().find(|(k, _)| k == key).map(|(_, v)| v),
            _ => None,
        }
    }
    pub fn as_str(&self) -> Option<&str> {
        match self {
            V::Str(s) => Some(s),
            _ => None,
        }
    }
}

pub fn loads(s: &str) -> Option<V<'_>> {
    let mut p = P {
        b: s.as_bytes(),
        s,
        i: 0,
    };
    p.ws();
    let v = p.value(0)?;
    p.ws();
    (p.i == p.b.len()).then_some(v)
}

struct P<'a> {
    b: &'a [u8],
    s: &'a str,
    i: usize,
}

impl<'a> P<'a> {
    fn ws(&mut self) {
        while self.i < self.b.len() && matches!(self.b[self.i], b' ' | b'\t' | b'\n' | b'\r') {
            self.i += 1;
        }
    }

    fn eat(&mut self, lit: &str) -> bool {
        if self.s[self.i..].starts_with(lit) {
            self.i += lit.len();
            true
        } else {
            false
        }
    }

    fn value(&mut self, depth: usize) -> Option<V<'a>> {
        if depth > 900 {
            return None;
        }
        match *self.b.get(self.i)? {
            b'{' => {
                self.i += 1;
                let mut items: Vec<(Cow<'a, str>, V<'a>)> = Vec::new();
                // Python keeps a repeated key at its first position with its last value.
                let mut seen: std::collections::HashMap<Cow<'a, str>, usize> = Default::default();
                self.ws();
                if self.eat("}") {
                    return Some(V::Obj(items));
                }
                loop {
                    self.ws();
                    if self.b.get(self.i) != Some(&b'"') {
                        return None;
                    }
                    let k = self.string()?;
                    self.ws();
                    if !self.eat(":") {
                        return None;
                    }
                    self.ws();
                    let v = self.value(depth + 1)?;
                    match seen.get(&k) {
                        Some(&at) => items[at].1 = v,
                        None => {
                            seen.insert(k.clone(), items.len());
                            items.push((k, v));
                        }
                    }
                    self.ws();
                    if self.eat("}") {
                        return Some(V::Obj(items));
                    }
                    if !self.eat(",") {
                        return None;
                    }
                }
            }
            b'[' => {
                self.i += 1;
                let mut items = Vec::new();
                self.ws();
                if self.eat("]") {
                    return Some(V::Arr(items));
                }
                loop {
                    self.ws();
                    items.push(self.value(depth + 1)?);
                    self.ws();
                    if self.eat("]") {
                        return Some(V::Arr(items));
                    }
                    if !self.eat(",") {
                        return None;
                    }
                }
            }
            b'"' => self.string().map(V::Str),
            _ if self.eat("null") => Some(V::Scalar),
            _ if self.eat("true") => Some(V::Bool(true)),
            _ if self.eat("false") => Some(V::Bool(false)),
            _ if self.eat("NaN") => Some(V::Scalar),
            _ if self.eat("Infinity") => Some(V::Scalar),
            _ if self.eat("-Infinity") => Some(V::Scalar),
            _ => self.number(),
        }
    }

    fn number(&mut self) -> Option<V<'a>> {
        let start = self.i;
        let digits = |p: &mut Self| {
            let s = p.i;
            while p.i < p.b.len() && p.b[p.i].is_ascii_digit() {
                p.i += 1;
            }
            p.i - s
        };
        if self.b.get(self.i) == Some(&b'-') {
            self.i += 1;
        }
        if self.b.get(self.i) == Some(&b'0') {
            self.i += 1;
        } else if digits(self) == 0 {
            return None;
        }
        let mut float = false;
        if self.b.get(self.i) == Some(&b'.')
            && self.b.get(self.i + 1).is_some_and(u8::is_ascii_digit)
        {
            self.i += 1;
            digits(self);
            float = true;
        }
        if matches!(self.b.get(self.i), Some(b'e' | b'E')) {
            let save = self.i;
            self.i += 1;
            if matches!(self.b.get(self.i), Some(b'+' | b'-')) {
                self.i += 1;
            }
            if digits(self) == 0 {
                self.i = save;
            } else {
                float = true;
            }
        }
        let text = &self.s[start..self.i];
        // An integer too large for i128 is still a valid number, as in Python.
        Some(if float {
            V::Scalar
        } else {
            text.parse().map(V::Int).unwrap_or(V::Scalar)
        })
    }

    /// A string starting at the current `"`.
    fn string(&mut self) -> Option<Cow<'a, str>> {
        self.i += 1;
        let start = self.i;
        let mut out: Option<String> = None;
        loop {
            // UTF-8 continuation bytes are >= 0x80, so a byte scan finds the ASCII stops.
            let stop = self.b[self.i..]
                .iter()
                .position(|&b| b == b'"' || b == b'\\' || b < 0x20)?;
            let run = &self.s[self.i..self.i + stop];
            self.i += stop;
            match self.b[self.i] {
                b'"' => {
                    self.i += 1;
                    return Some(match out {
                        None => Cow::Borrowed(&self.s[start..self.i - 1]),
                        Some(mut o) => {
                            o.push_str(run);
                            Cow::Owned(o)
                        }
                    });
                }
                b'\\' => {
                    let out = out.get_or_insert_with(String::new);
                    out.push_str(run);
                    self.i += 1;
                    let e = *self.b.get(self.i)?;
                    self.i += 1;
                    match e {
                        b'"' => out.push('"'),
                        b'\\' => out.push('\\'),
                        b'/' => out.push('/'),
                        b'b' => out.push('\x08'),
                        b'f' => out.push('\x0c'),
                        b'n' => out.push('\n'),
                        b'r' => out.push('\r'),
                        b't' => out.push('\t'),
                        b'u' => {
                            let hi = self.hex4()?;
                            if (0xd800..0xdc00).contains(&hi) && self.s[self.i..].starts_with("\\u")
                            {
                                let save = self.i;
                                self.i += 2;
                                let lo = self.hex4()?;
                                if (0xdc00..0xe000).contains(&lo) {
                                    out.push(char::from_u32(
                                        0x10000 + ((hi - 0xd800) << 10) + (lo - 0xdc00),
                                    )?);
                                    continue;
                                }
                                self.i = save;
                            }
                            out.push(char::from_u32(hi).unwrap_or('\u{fffd}'));
                        }
                        _ => return None,
                    }
                }
                _ => return None,
            }
        }
    }

    fn hex4(&mut self) -> Option<u32> {
        let h = self.s.get(self.i..self.i + 4)?;
        if !h.bytes().all(|b| b.is_ascii_hexdigit()) {
            return None;
        }
        self.i += 4;
        u32::from_str_radix(h, 16).ok()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn loads_like_python() {
        let v = loads(r#" {"b": [1, 1700000000123456789, -2.5e3, NaN], "a": "x\u00e9\ud83d\ude00", "b": null} "#).unwrap();
        let V::Obj(items) = &v else { panic!() };
        assert_eq!(
            items.iter().map(|(k, _)| k.as_ref()).collect::<Vec<&str>>(),
            ["b", "a"]
        );
        assert!(matches!(v.get("b"), Some(V::Scalar)));
        assert_eq!(v.get("a").and_then(V::as_str), Some("xé😀"));
        assert!(loads(r#"{"a": "x"} y"#).is_none());
        assert!(loads("\"a\nb\"").is_none());
        assert!(
            matches!(loads("[1700000000123456789]"), Some(V::Arr(a)) if matches!(a[0], V::Int(1700000000123456789)))
        );
    }
}
