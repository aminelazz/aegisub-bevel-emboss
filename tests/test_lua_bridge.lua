-- Standalone Lua 5.1 verification test for bevel_emboss.lua
-- Mocks the Aegisub Automation 4 API and validates JSON UTF-8 codec,
-- ASS color/style/tag parsing, worker command generation, and ASS insertion.

local registered = nil
aegisub = {
    register_macro = function(name, desc, fn)
        registered = { name = name, desc = desc, fn = fn }
    end,
    set_undo_point = function() end,
    dialog = { display = function() return "Cancel", {} end, open = function() return nil end },
    project_properties = function() return { video_file = "", video_position = 0 } end,
    ms_from_frame = function() return 0 end,
    decode_path = function(p) return p end,
}

dofile("bevel_emboss.lua")
assert(registered ~= nil, "Macro must register with aegisub.register_macro")
local T = _G.__BEVEL_EMBOSS_TEST__
assert(type(T) == "table", "Test export table missing")

-- 1. Pure-Lua UTF-8 JSON round-trip (including Arabic text & special chars)
local sample = {
    text = "أهلاً بكم — \"Bevel 3D\"\nLine 2",
    num = 42.5,
    flag = true,
    off = false,
    arr = { 1, 2, 3, "بِسْمِ" },
}
local encoded = T.json.encode(sample)
local decoded, err = T.json.decode(encoded)
assert(not err, "JSON decode failed: " .. tostring(err))
assert(decoded.text == sample.text, "UTF-8 string round-trip mismatch")
assert(decoded.num == 42.5, "Number mismatch")
assert(decoded.flag == true and decoded.off == false, "Boolean mismatch")
assert(#decoded.arr == 4 and decoded.arr[4] == "بِسْمِ", "Array mismatch")

-- Unicode escape decoding check
local udec, uerr = T.json.decode('{"s":"\\u0623\\u0647\\u0644\\u0627"}')
assert(not uerr and udec.s == "أهلا", "Unicode \\uXXXX decode mismatch")

-- 2. ASS color conversion (AABBGGRR / BBGGRR -> #RRGGBB)
assert(T.ass_color_to_hex("&H00FF8800&") == "#0088FF", "ASS BGR color conversion failed")
assert(T.ass_color_to_hex("&H332211&") == "#112233", "ASS 6-digit color conversion failed")

-- 3. Script meta, style inheritance & tag parsing
local subs = {
    { class = "info", key = "PlayResX", value = "1280" },
    { class = "info", key = "PlayResY", value = "720" },
    {
        class = "style", name = "Sign", fontname = "Arial", fontsize = 60,
        bold = true, italic = false, color1 = "&H000080FF&", color3 = "&H00000000&",
        outline = 2, shadow = 1, align = 5, scale_x = 100, scale_y = 100, margin_t = 20,
    },
    {
        class = "dialogue", layer = 2, start_time = 1000, end_time = 4000,
        style = "Sign", actor = "Main", effect = "", comment = false,
        text = "{\\an8\\pos(640,120)\\fnCairo\\fs84\\b1\\i1\\1c&H00AA55&\\bord3\\frz-10\\fad(100,200)}مرحباً\\NWorld",
    },
}
subs.insert = function(idx, item) table.insert(subs, idx, item) end

local prx, pry, styles = T.collect_script_meta(subs)
assert(prx == 1280 and pry == 720, "PlayRes extraction failed")
assert(styles["Sign"] ~= nil, "Style extraction failed")

local spec = T.parse_line_spec(subs[4], 4, prx, pry, styles)
assert(spec.font_name == "Cairo", "Font override failed")
assert(spec.font_size == 84, "Font size override failed")
assert(spec.bold == true and spec.italic == true, "Bold/Italic override failed")
assert(spec.fill_color == "#55AA00", "Fill color override failed: " .. spec.fill_color)
assert(spec.bord == 3, "Border override failed")
assert(spec.an == 8 and spec.pos_x == 640 and spec.pos_y == 120, "pos/an override failed")
assert(spec.frz == -10, "frz override failed")
assert(spec.fad[1] == 100 and spec.fad[2] == 200, "fad override failed")
assert(spec.text == "مرحباً\\NWorld", "Clean text mismatch: " .. spec.text)

-- 4. Worker command generation
local cmd_py = T.build_worker_command("/tmp/bevel_worker.py", "/tmp/payload.json")
assert(cmd_py:match("^python3 "), "Expected python3 prefix for .py on Linux")
local cmd_bin = T.build_worker_command("/tmp/bevel_worker", "/tmp/payload.json")
assert(not cmd_bin:match("^python3 "), "Expected direct exec for compiled binary")

-- 5. ASS line insertion & commenting out guide line
local inserted = T.apply_result_to_subs(subs, {
    applied = true,
    results = {
        {
            line_index = 4,
            generated_lines = {
                { layer = 2, effect = "bevel-base", text = "BASE" },
                { layer = 3, effect = "bevel-shadow", text = "SHADOW" },
                { layer = 4, effect = "bevel-highlight", text = "HIGHLIGHT" },
            },
        },
    },
})
assert(inserted == 3, "Expected 3 inserted lines, got " .. tostring(inserted))
assert(subs[4].text == "BASE" and subs[4].comment == false, "Layer 0 base mismatch")
assert(subs[5].text == "SHADOW" and subs[5].layer == 3, "Layer 1 shadow mismatch")
assert(subs[6].text == "HIGHLIGHT" and subs[6].layer == 4, "Layer 2 highlight mismatch")
assert(subs[7].comment == true, "Original guide line must be commented out")

-- 6. Extra italic & style angle edge cases (st.italic=1, st.angle=12, \i-1, \iclip)
local styles2 = {
    Ital = {
        fontname = "Cairo", fontsize = 130, bold = 1, italic = 1,
        color1 = "&H00FFFFFF&", color3 = "&H00000000&",
        outline = 0, shadow = 0, align = 5, scale_x = 100, scale_y = 100, angle = 12,
    },
}
local sp_style = T.parse_line_spec({ style = "Ital", text = "{\\iclip(0,0,10,10)}نص" }, 1, 1920, 1080, styles2)
assert(sp_style.italic == true, "st.italic=1 should enable italic and \\iclip must not disable it")
assert(sp_style.bold == true, "st.bold=1 should enable bold")
assert(sp_style.frz == 12, "st.angle should inherit into frz")

local sp_neg = T.parse_line_spec({ style = "Sign", text = "{\\i-1}نص" }, 2, 1920, 1080, styles)
assert(sp_neg.italic == true, "\\i-1 should enable italic")

local sp_off = T.parse_line_spec({ style = "Ital", text = "{\\i0}نص" }, 3, 1920, 1080, styles2)
assert(sp_off.italic == false, "\\i0 should disable style italic")

print("ALL LUA BRIDGE TESTS PASSED")
