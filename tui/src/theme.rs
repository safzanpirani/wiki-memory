//! Cohesive color palettes for wiki-tui.
//!
//! Every colour drawn on screen comes from a `Palette` role (`Color::Rgb`).
//! No named ANSI colours or bare `Color::Rgb` literals appear outside this module.

use ratatui::style::{Color, Style};

#[derive(Clone, Copy, PartialEq, Eq, Default, Debug)]
pub struct Rgb(pub u8, pub u8, pub u8);

impl Rgb {
    pub const fn new(r: u8, g: u8, b: u8) -> Self {
        Self(r, g, b)
    }

    /// Mix `other` into `self`; `0.0` returns `self`, `1.0` returns `other`.
    pub fn mix(self, other: Rgb, t: f32) -> Rgb {
        let t = t.clamp(0.0, 1.0);
        let lerp = |a: u8, b: u8| (a as f32 + (b as f32 - a as f32) * t).round() as u8;
        Rgb(
            lerp(self.0, other.0),
            lerp(self.1, other.1),
            lerp(self.2, other.2),
        )
    }

    pub const fn c(self) -> Color {
        Color::Rgb(self.0, self.1, self.2)
    }

    pub const fn fg(self) -> Style {
        Style::new().fg(self.c())
    }
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub struct Palette {
    pub background: Rgb,
    pub panel: Rgb,
    pub border: Rgb,
    pub text: Rgb,
    pub dim: Rgb,
    pub accent: Rgb,
    pub selected: Rgb,
    pub danger: Rgb,
    pub success: Rgb,
    pub warning: Rgb,
}

impl Palette {
    pub fn code_bg(&self) -> Rgb {
        self.background.mix(self.panel, 0.72)
    }

    pub fn inline_code_bg(&self) -> Rgb {
        self.background.mix(self.selected, 0.55)
    }

    pub fn header_bg(&self) -> Rgb {
        self.background.mix(self.panel, 0.55)
    }

    pub fn wikilink(&self) -> Rgb {
        self.accent
    }

    pub fn broken_link(&self) -> Rgb {
        self.danger.mix(self.dim, 0.25)
    }

    pub fn heading_1(&self) -> Rgb {
        self.text.mix(self.accent, 0.35)
    }

    pub fn heading_2(&self) -> Rgb {
        self.accent.mix(self.text, 0.22)
    }

    pub fn heading_3(&self) -> Rgb {
        self.warning.mix(self.text, 0.35)
    }

    pub fn kind_color(&self, kind: &str) -> Rgb {
        match kind {
            "project" => self.accent,
            "tool" => self.success,
            "machine" => self.warning,
            "topic" => self.accent.mix(self.success, 0.5),
            "feedback" => self.danger.mix(self.warning, 0.45),
            "user" => self.accent.mix(self.danger, 0.45),
            "inbox" => self.warning.mix(self.accent, 0.35),
            _ => self.dim,
        }
    }

    pub fn black() -> Rgb {
        Rgb(0, 0, 0)
    }
}

#[derive(Clone, Copy, Debug)]
pub struct Theme {
    pub name: &'static str,
    pub label: &'static str,
    pub source: &'static str,
    pub palette: Palette,
}

pub const THEMES: &[Theme] = &[
    Theme {
        name: "tokyo-night",
        label: "Tokyo Night",
        source: "dark",
        palette: Palette {
            background: Rgb::new(0x16, 0x18, 0x22),
            panel: Rgb::new(0x1f, 0x23, 0x35),
            border: Rgb::new(0x3b, 0x42, 0x61),
            text: Rgb::new(0xc8, 0xd3, 0xf5),
            dim: Rgb::new(0x73, 0x7a, 0xa2),
            accent: Rgb::new(0x7a, 0xa2, 0xf7),
            selected: Rgb::new(0x28, 0x34, 0x57),
            danger: Rgb::new(0xf7, 0x76, 0x8e),
            success: Rgb::new(0x9e, 0xce, 0x6a),
            warning: Rgb::new(0xe0, 0xaf, 0x68),
        },
    },
    Theme {
        name: "catppuccin-mocha",
        label: "Catppuccin Mocha",
        source: "dark",
        palette: Palette {
            background: Rgb::new(0x1e, 0x1e, 0x2e),
            panel: Rgb::new(0x18, 0x18, 0x25),
            border: Rgb::new(0x45, 0x47, 0x5a),
            text: Rgb::new(0xcd, 0xd6, 0xf4),
            dim: Rgb::new(0x7f, 0x84, 0x9c),
            accent: Rgb::new(0x89, 0xb4, 0xfa),
            selected: Rgb::new(0x31, 0x32, 0x44),
            danger: Rgb::new(0xf3, 0x8b, 0xa8),
            success: Rgb::new(0xa6, 0xe3, 0xa1),
            warning: Rgb::new(0xf9, 0xe2, 0xaf),
        },
    },
    Theme {
        name: "rose-pine",
        label: "Rosé Pine",
        source: "dark",
        palette: Palette {
            background: Rgb::new(0x19, 0x17, 0x24),
            panel: Rgb::new(0x1f, 0x1d, 0x2e),
            border: Rgb::new(0x40, 0x3d, 0x52),
            text: Rgb::new(0xe0, 0xde, 0xf4),
            dim: Rgb::new(0x90, 0x8c, 0xaa),
            accent: Rgb::new(0xc4, 0xa7, 0xe7),
            selected: Rgb::new(0x26, 0x23, 0x3a),
            danger: Rgb::new(0xeb, 0x6f, 0x92),
            success: Rgb::new(0x9c, 0xcf, 0xd8),
            warning: Rgb::new(0xf6, 0xc1, 0x77),
        },
    },
    Theme {
        name: "gruvbox-dark",
        label: "Gruvbox Dark",
        source: "dark",
        palette: Palette {
            background: Rgb::new(0x1d, 0x20, 0x21),
            panel: Rgb::new(0x28, 0x28, 0x28),
            border: Rgb::new(0x50, 0x49, 0x45),
            text: Rgb::new(0xeb, 0xdb, 0xb2),
            dim: Rgb::new(0xa8, 0x99, 0x84),
            accent: Rgb::new(0x83, 0xa5, 0x98),
            selected: Rgb::new(0x3c, 0x38, 0x36),
            danger: Rgb::new(0xfb, 0x49, 0x34),
            success: Rgb::new(0xb8, 0xbb, 0x26),
            warning: Rgb::new(0xfa, 0xbd, 0x2f),
        },
    },
    Theme {
        name: "nord",
        label: "Nord",
        source: "dark",
        palette: Palette {
            background: Rgb::new(0x24, 0x29, 0x33),
            panel: Rgb::new(0x2e, 0x34, 0x40),
            border: Rgb::new(0x4c, 0x56, 0x6a),
            text: Rgb::new(0xec, 0xef, 0xf4),
            dim: Rgb::new(0x81, 0x8c, 0x9e),
            accent: Rgb::new(0x88, 0xc0, 0xd0),
            selected: Rgb::new(0x3b, 0x42, 0x52),
            danger: Rgb::new(0xbf, 0x61, 0x6a),
            success: Rgb::new(0xa3, 0xbe, 0x8c),
            warning: Rgb::new(0xeb, 0xcb, 0x8b),
        },
    },
    Theme {
        name: "wikipedia-light",
        label: "Wikipedia Paper",
        source: "light",
        palette: Palette {
            background: Rgb::new(0xf8, 0xf9, 0xfa),
            panel: Rgb::new(0xea, 0xec, 0xf0),
            border: Rgb::new(0xc8, 0xcc, 0xd1),
            text: Rgb::new(0x20, 0x21, 0x22),
            dim: Rgb::new(0x54, 0x59, 0x5d),
            accent: Rgb::new(0x33, 0x66, 0xcc),
            selected: Rgb::new(0xd9, 0xe4, 0xf7),
            danger: Rgb::new(0xb3, 0x24, 0x24),
            success: Rgb::new(0x14, 0x86, 0x6d),
            warning: Rgb::new(0xac, 0x66, 0x00),
        },
    },
    Theme {
        name: "solarized-light",
        label: "Solarized Light",
        source: "light",
        palette: Palette {
            background: Rgb::new(0xfd, 0xf6, 0xe3),
            panel: Rgb::new(0xee, 0xe8, 0xd5),
            border: Rgb::new(0xc9, 0xc1, 0xaa),
            text: Rgb::new(0x07, 0x36, 0x42),
            dim: Rgb::new(0x65, 0x7b, 0x83),
            accent: Rgb::new(0x26, 0x8b, 0xd2),
            selected: Rgb::new(0xe2, 0xdc, 0xc7),
            danger: Rgb::new(0xdc, 0x32, 0x2f),
            success: Rgb::new(0x85, 0x99, 0x00),
            warning: Rgb::new(0xb5, 0x89, 0x00),
        },
    },
];

pub fn find_theme(name: &str) -> Option<usize> {
    let q = name.trim().to_lowercase();
    THEMES
        .iter()
        .position(|t| t.name == q || t.label.to_lowercase() == q)
}
