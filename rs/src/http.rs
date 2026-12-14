//! Just enough HTTP/1.1 for the hosted wiki: one exchange per connection (`Connection: close`) and
//! `Content-Length` bodies. There is no TLS: the service listens on a Tailscale address only.

use std::io::{Read, Write};

const MAX_HEAD: usize = 16 * 1024;

pub struct Message {
    /// The request line or the status line.
    pub start: String,
    /// Header names lowercased, in order.
    pub headers: Vec<(String, String)>,
    pub body: Vec<u8>,
}

impl Message {
    pub fn header(&self, name: &str) -> Option<&str> {
        self.headers
            .iter()
            .find(|(k, _)| k == name)
            .map(|(_, v)| v.as_str())
    }
}

/// One message: the head up to its blank line, then `Content-Length` bytes of body (at most
/// `max_body`). Without a `Content-Length`, a response body (`to_eof`) runs to the end of the stream
/// and a request has none.
pub fn read_message(r: &mut impl Read, max_body: usize, to_eof: bool) -> Result<Message, String> {
    let mut buf = Vec::with_capacity(4096);
    let mut chunk = [0u8; 8192];
    let head_end = loop {
        if let Some(i) = buf.windows(4).position(|w| w == b"\r\n\r\n") {
            break i;
        }
        if buf.len() > MAX_HEAD {
            return Err("header too large".into());
        }
        let n = r.read(&mut chunk).map_err(|e| e.to_string())?;
        if n == 0 {
            return Err("connection closed before the header ended".into());
        }
        buf.extend_from_slice(&chunk[..n]);
    };
    let head = std::str::from_utf8(&buf[..head_end]).map_err(|_| "header is not UTF-8")?;
    let mut lines = head.split("\r\n");
    let start = lines.next().unwrap_or_default().to_string();
    let mut headers = Vec::new();
    for line in lines {
        let (k, v) = line.split_once(':').ok_or("malformed header line")?;
        headers.push((k.trim().to_ascii_lowercase(), v.trim().to_string()));
    }
    let mut msg = Message {
        start,
        headers,
        body: buf[head_end + 4..].to_vec(),
    };
    if msg.header("transfer-encoding").is_some() {
        return Err("chunked bodies are not supported".into());
    }
    match msg.header("content-length") {
        Some(v) => {
            let len: usize = v.parse().map_err(|_| "bad Content-Length")?;
            if len > max_body {
                return Err("body too large".into());
            }
            if msg.body.len() < len {
                let have = msg.body.len();
                msg.body.resize(len, 0);
                r.read_exact(&mut msg.body[have..])
                    .map_err(|e| e.to_string())?;
            }
            msg.body.truncate(len);
        }
        None if to_eof => {
            r.take((max_body + 1 - msg.body.len().min(max_body)) as u64)
                .read_to_end(&mut msg.body)
                .map_err(|e| e.to_string())?;
            if msg.body.len() > max_body {
                return Err("body too large".into());
            }
        }
        None => msg.body.clear(),
    }
    Ok(msg)
}

pub fn write_message(
    w: &mut impl Write,
    start: &str,
    headers: &[(&str, &str)],
    body: &[u8],
) -> std::io::Result<()> {
    let mut head = format!("{start}\r\n");
    for (k, v) in headers {
        head.push_str(&format!("{k}: {v}\r\n"));
    }
    head.push_str(&format!(
        "Content-Length: {}\r\nConnection: close\r\n\r\n",
        body.len()
    ));
    w.write_all(head.as_bytes())?;
    w.write_all(body)?;
    w.flush()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reads_split_head_and_body() {
        let raw = b"POST /v1/run HTTP/1.1\r\nContent-Length: 5\r\nAuthorization: Bearer x\r\n\r\nhelloEXTRA";
        // a reader that hands out three bytes at a time, as a slow socket would
        struct Slow<'a>(&'a [u8]);
        impl Read for Slow<'_> {
            fn read(&mut self, buf: &mut [u8]) -> std::io::Result<usize> {
                let n = self.0.len().min(3).min(buf.len());
                buf[..n].copy_from_slice(&self.0[..n]);
                self.0 = &self.0[n..];
                Ok(n)
            }
        }
        let m = read_message(&mut Slow(raw), 100, false).unwrap();
        assert_eq!(m.start, "POST /v1/run HTTP/1.1");
        assert_eq!(m.header("authorization"), Some("Bearer x"));
        assert_eq!(m.body, b"hello");
        assert!(read_message(&mut &raw[..], 4, false).is_err());
        let resp = b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\nto the end";
        assert_eq!(
            read_message(&mut &resp[..], 100, true).unwrap().body,
            b"to the end"
        );
        assert!(read_message(&mut &resp[..], 5, true).is_err());
    }
}
