-- Aegisub Automation 4 Macro: 3D Bevel & Emboss Studio Bridge
-- Launches bevel_worker.py (or compiled executable) with the active/selected
-- subtitle lines, styles, parsed ASS tags, and active video frame metadata.
-- Zero external Lua dependencies; pure-Lua 5.1 UTF-8 JSON codec included.

script_name = "3D Bevel & Emboss Studio"
script_description = "Transform Arabic/Latin subtitle lines into multi-layered 3D Bevel & Emboss ASS signs."
script_author = "aminelazz"
script_version = "1.0.0"

local IS_WINDOWS = (package.config:sub(1, 1) == "\\")

-- ---------------------------------------------------------------------------
-- Pure-Lua 5.1 UTF-8 JSON Encoder / Decoder
-- ---------------------------------------------------------------------------
local json = {}

local function codepoint_to_utf8(cp)
    if cp <= 0x7F then
        return string.char(cp)
    elseif cp <= 0x7FF then
        return string.char(
            0xC0 + math.floor(cp / 0x40),
            0x80 + (cp % 0x40)
        )
    elseif cp <= 0xFFFF then
        return string.char(
            0xE0 + math.floor(cp / 0x1000),
            0x80 + (math.floor(cp / 0x40) % 0x40),
            0x80 + (cp % 0x40)
        )
    elseif cp <= 0x10FFFF then
        return string.char(
            0xF0 + math.floor(cp / 0x40000),
            0x80 + (math.floor(cp / 0x1000) % 0x40),
            0x80 + (math.floor(cp / 0x40) % 0x40),
            0x80 + (cp % 0x40)
        )
    end
    return ""
end

local function is_array(t)
    if type(t) ~= "table" then return false end
    local count = 0
    local max_idx = 0
    for k, _ in pairs(t) do
        if type(k) ~= "number" or k < 1 or math.floor(k) ~= k then
            return false
        end
        count = count + 1
        if k > max_idx then max_idx = k end
    end
    return count == max_idx
end

local function escape_json_string(s)
    local map = {
        ['"'] = '\\"',
        ['\\'] = '\\\\',
        ['\b'] = '\\b',
        ['\f'] = '\\f',
        ['\n'] = '\\n',
        ['\r'] = '\\r',
        ['\t'] = '\\t',
    }
    return '"' .. s:gsub('[%z\1-\31\\"]', function(c)
        return map[c] or string.format("\\u%04x", string.byte(c))
    end) .. '"'
end

function json.encode(val)
    local tv = type(val)
    if val == nil then
        return "null"
    elseif tv == "boolean" then
        return val and "true" or "false"
    elseif tv == "number" then
        if val ~= val or val == math.huge or val == -math.huge then
            return "null"
        end
        if math.floor(val) == val and math.abs(val) < 1e15 then
            return string.format("%.0f", val)
        end
        return tostring(val)
    elseif tv == "string" then
        return escape_json_string(val)
    elseif tv == "table" then
        local parts = {}
        if is_array(val) then
            for i = 1, #val do
                parts[#parts + 1] = json.encode(val[i])
            end
            return "[" .. table.concat(parts, ",") .. "]"
        else
            for k, v in pairs(val) do
                if type(k) == "string" then
                    parts[#parts + 1] = escape_json_string(k) .. ":" .. json.encode(v)
                end
            end
            return "{" .. table.concat(parts, ",") .. "}"
        end
    end
    return "null"
end

function json.decode(str)
    if type(str) ~= "string" then
        return nil, "JSON input must be a string"
    end
    -- Strip optional UTF-8 BOM
    if str:sub(1, 3) == "\239\187\191" then
        str = str:sub(4)
    end
    local pos = 1
    local len = #str

    local function skip_ws()
        local _, e = str:find("^[ \t\r\n]+", pos)
        if e then pos = e + 1 end
    end

    local parse_value

    local function parse_string()
        pos = pos + 1 -- skip opening quote
        local chunks = {}
        while pos <= len do
            local ch = str:sub(pos, pos)
            if ch == '"' then
                pos = pos + 1
                return table.concat(chunks)
            elseif ch == "\\" then
                pos = pos + 1
                local esc = str:sub(pos, pos)
                if esc == '"' or esc == "\\" or esc == "/" then
                    chunks[#chunks + 1] = esc
                elseif esc == "b" then
                    chunks[#chunks + 1] = "\b"
                elseif esc == "f" then
                    chunks[#chunks + 1] = "\f"
                elseif esc == "n" then
                    chunks[#chunks + 1] = "\n"
                elseif esc == "r" then
                    chunks[#chunks + 1] = "\r"
                elseif esc == "t" then
                    chunks[#chunks + 1] = "\t"
                elseif esc == "u" then
                    local hex = str:sub(pos + 1, pos + 4)
                    local cp = tonumber(hex, 16)
                    if not cp then return nil, "Invalid unicode escape at " .. pos end
                    pos = pos + 4
                    -- Handle UTF-16 surrogate pairs
                    if cp >= 0xD800 and cp <= 0xDBFF and str:sub(pos + 1, pos + 2) == "\\u" then
                        local hex2 = str:sub(pos + 3, pos + 6)
                        local cp2 = tonumber(hex2, 16)
                        if cp2 and cp2 >= 0xDC00 and cp2 <= 0xDFFF then
                            cp = 0x10000 + ((cp - 0xD800) * 0x400) + (cp2 - 0xDC00)
                            pos = pos + 6
                        end
                    end
                    chunks[#chunks + 1] = codepoint_to_utf8(cp)
                else
                    chunks[#chunks + 1] = esc
                end
                pos = pos + 1
            else
                local next_special = str:find('[\\"]', pos)
                if next_special then
                    chunks[#chunks + 1] = str:sub(pos, next_special - 1)
                    pos = next_special
                else
                    return nil, "Unterminated string"
                end
            end
        end
        return nil, "Unterminated string"
    end

    local function parse_number()
        local s, e = str:find("^-?%d+%.?%d*[eE]?[+-]?%d*", pos)
        if not s then return nil, "Invalid number at " .. pos end
        local num = tonumber(str:sub(s, e))
        if not num then return nil, "Invalid number at " .. pos end
        pos = e + 1
        return num
    end

    local function parse_array()
        pos = pos + 1 -- skip '['
        local arr = {}
        skip_ws()
        if str:sub(pos, pos) == "]" then
            pos = pos + 1
            return arr
        end
        while pos <= len do
            local val, err = parse_value()
            if err then return nil, err end
            arr[#arr + 1] = val
            skip_ws()
            local ch = str:sub(pos, pos)
            if ch == "]" then
                pos = pos + 1
                return arr
            elseif ch == "," then
                pos = pos + 1
                skip_ws()
            else
                return nil, "Expected ',' or ']' at " .. pos
            end
        end
        return nil, "Unterminated array"
    end

    local function parse_object()
        pos = pos + 1 -- skip '{'
        local obj = {}
        skip_ws()
        if str:sub(pos, pos) == "}" then
            pos = pos + 1
            return obj
        end
        while pos <= len do
            skip_ws()
            if str:sub(pos, pos) ~= '"' then
                return nil, "Expected string key at " .. pos
            end
            local key, err = parse_string()
            if err then return nil, err end
            skip_ws()
            if str:sub(pos, pos) ~= ":" then
                return nil, "Expected ':' at " .. pos
            end
            pos = pos + 1
            skip_ws()
            local val
            val, err = parse_value()
            if err then return nil, err end
            obj[key] = val
            skip_ws()
            local ch = str:sub(pos, pos)
            if ch == "}" then
                pos = pos + 1
                return obj
            elseif ch == "," then
                pos = pos + 1
                skip_ws()
            else
                return nil, "Expected ',' or '}' at " .. pos
            end
        end
        return nil, "Unterminated object"
    end

    parse_value = function()
        skip_ws()
        local ch = str:sub(pos, pos)
        if ch == '"' then
            return parse_string()
        elseif ch == "{" then
            return parse_object()
        elseif ch == "[" then
            return parse_array()
        elseif ch == "t" and str:sub(pos, pos + 3) == "true" then
            pos = pos + 4
            return true
        elseif ch == "f" and str:sub(pos, pos + 4) == "false" then
            pos = pos + 5
            return false
        elseif ch == "n" and str:sub(pos, pos + 3) == "null" then
            pos = pos + 4
            return nil
        elseif ch == "-" or ch:match("%d") then
            return parse_number()
        end
        return nil, "Unexpected character '" .. ch .. "' at " .. pos
    end

    return parse_value()
end

-- ---------------------------------------------------------------------------
-- Cross-Platform Config & Filesystem Helpers
-- ---------------------------------------------------------------------------
local function get_config_dir()
    if IS_WINDOWS then
        local appdata = os.getenv("APPDATA") or os.getenv("USERPROFILE") or "."
        return appdata .. "\\aegisub\\config"
    else
        local home = os.getenv("HOME") or "."
        return home .. "/.config/aegisub/config"
    end
end

local function get_config_path()
    local sep = IS_WINDOWS and "\\" or "/"
    return get_config_dir() .. sep .. "aegisub-bevel-emboss.json"
end

local function get_temp_dir()
    if IS_WINDOWS then
        return os.getenv("TEMP") or os.getenv("TMP") or "."
    else
        return os.getenv("TMPDIR") or "/tmp"
    end
end

local function shell_quote(s)
    if IS_WINDOWS then
        return '"' .. tostring(s):gsub('"', '""') .. '"'
    else
        return "'" .. tostring(s):gsub("'", "'\\''") .. "'"
    end
end

local function ensure_dir(dir)
    if IS_WINDOWS then
        os.execute('mkdir "' .. dir:gsub("/", "\\") .. '" 2>nul')
    else
        os.execute("mkdir -p " .. shell_quote(dir) .. " 2>/dev/null")
    end
end

local function read_file(path)
    local fh = io.open(path, "rb")
    if not fh then return nil end
    local content = fh:read("*a")
    fh:close()
    return content
end

local function write_file(path, content)
    local fh, err = io.open(path, "wb")
    if not fh then return false, err end
    fh:write(content)
    fh:close()
    return true
end

local function load_config()
    local raw = read_file(get_config_path())
    if not raw or raw == "" then return {} end
    local data, err = json.decode(raw)
    if err or type(data) ~= "table" then return {} end
    return data
end

local function save_config(updates)
    local cfg_dir = get_config_dir()
    ensure_dir(cfg_dir)
    local merged = load_config()
    for k, v in pairs(updates) do
        merged[k] = v
    end
    return write_file(get_config_path(), json.encode(merged))
end

local function dirname(path)
    if not path or path == "" then return "" end
    local dir = path:match("^(.*)[/\\][^/\\]+$")
    return dir or ""
end

local function exec_ok(ret)
    -- Lua 5.1 returns integer 0 on success; Lua 5.2+ returns boolean true
    return ret == 0 or ret == true
end

-- ---------------------------------------------------------------------------
-- ASS Color, Style & Override Tag Parsing
-- ---------------------------------------------------------------------------
local function ass_color_to_hex(ass_str, fallback)
    if type(ass_str) ~= "string" or ass_str == "" then
        return fallback or "#FFFFFF"
    end
    local hex = ass_str:match("&[Hh]([0-9a-fA-F]+)&?")
    if not hex then
        return fallback or "#FFFFFF"
    end
    if #hex < 6 then
        hex = string.rep("0", 6 - #hex) .. hex
    elseif #hex == 8 then
        hex = hex:sub(3) -- strip AA in AABBGGRR
    elseif #hex > 6 then
        hex = hex:sub(-6)
    end
    local b = hex:sub(1, 2)
    local g = hex:sub(3, 4)
    local r = hex:sub(5, 6)
    return "#" .. (r .. g .. b):upper()
end

local function collect_script_meta(subs)
    local play_res_x = 1920
    local play_res_y = 1080
    local styles = {}
    for i = 1, #subs do
        local line = subs[i]
        if line.class == "info" then
            local k = (line.key or ""):lower()
            if k == "playresx" then
                local v = tonumber(line.value)
                if v and v > 0 then play_res_x = v end
            elseif k == "playresy" then
                local v = tonumber(line.value)
                if v and v > 0 then play_res_y = v end
            end
        elseif line.class == "style" then
            styles[line.name] = line
        end
    end
    return play_res_x, play_res_y, styles
end

local function parse_line_spec(line, line_index, play_res_x, play_res_y, styles)
    local st = styles[line.style] or {}
    local raw_text = line.text or ""

    local spec = {
        line_index = line_index,
        layer = line.layer or 0,
        start_time = line.start_time or 0,
        end_time = line.end_time or 5000,
        style_name = line.style or "Default",
        actor = line.actor or "",
        effect = line.effect or "",
        font_name = st.fontname or "",
        font_size = tonumber(st.fontsize) or 72,
        bold = st.bold == true or st.bold == -1 or st.bold == 1,
        italic = st.italic == true or st.italic == -1 or st.italic == 1,
        fill_color = ass_color_to_hex(st.color1, "#FFFFFF"),
        outline_color = ass_color_to_hex(st.color3, "#000000"),
        fill_alpha = nil,
        outline_alpha = nil,
        bord = tonumber(st.outline) or 0,
        shad = tonumber(st.shadow) or 0,
        an = tonumber(st.align) or 2,
        pos_x = play_res_x / 2,
        pos_y = play_res_y / 2,
        move = nil,
        fscx = tonumber(st.scale_x) or 100,
        fscy = tonumber(st.scale_y) or 100,
        frz = tonumber(st.angle) or 0,
        fad = nil,
        play_res_x = play_res_x,
        play_res_y = play_res_y,
    }

    -- Apply default vertical position if no \pos/\move tag is present
    local row = math.floor((spec.an - 1) / 3)
    if row == 0 then
        spec.pos_y = play_res_y - (tonumber(st.margin_t) or 40)
    elseif row == 2 then
        spec.pos_y = tonumber(st.margin_t) or 40
    end

    -- Parse override tags from {...} blocks (using first/active values)
    for block in raw_text:gmatch("{(.-)}") do
        local fn = block:match("\\fn([^\\}]+)")
        if fn then spec.font_name = fn:gsub("^%s+", ""):gsub("%s+$", "") end

        local fs = block:match("\\fs([%d%.]+)")
        if fs then spec.font_size = tonumber(fs) or spec.font_size end

        local b = block:match("\\b(%d+)")
        if b then
            local bv = tonumber(b) or 0
            spec.bold = (bv == 1 or bv >= 600)
        end

        local it = block:match("\\i(%-?%d+)")
        if it then spec.italic = ((tonumber(it) or 0) ~= 0) end

        local c1 = block:match("\\1c(&[Hh][0-9a-fA-F]+&?)") or block:match("\\c(&[Hh][0-9a-fA-F]+&?)")
        if c1 then spec.fill_color = ass_color_to_hex(c1, spec.fill_color) end

        local c3 = block:match("\\3c(&[Hh][0-9a-fA-F]+&?)")
        if c3 then spec.outline_color = ass_color_to_hex(c3, spec.outline_color) end

        local a1 = block:match("\\1a(&[Hh][0-9a-fA-F]+&?)")
        if a1 then spec.fill_alpha = a1:upper() end

        local a3 = block:match("\\3a(&[Hh][0-9a-fA-F]+&?)")
        if a3 then spec.outline_alpha = a3:upper() end

        local bord = block:match("\\bord([%d%.]+)")
        if bord then spec.bord = tonumber(bord) or spec.bord end

        local shad = block:match("\\shad([%d%.]+)")
        if shad then spec.shad = tonumber(shad) or spec.shad end

        local an = block:match("\\an([1-9])")
        if an then spec.an = tonumber(an) or spec.an end

        local fscx = block:match("\\fscx([%d%.]+)")
        if fscx then spec.fscx = tonumber(fscx) or spec.fscx end

        local fscy = block:match("\\fscy([%d%.]+)")
        if fscy then spec.fscy = tonumber(fscy) or spec.fscy end

        local frz = block:match("\\frz([%-?%d%.]+)") or block:match("\\fr([%-?%d%.]+)")
        if frz then spec.frz = tonumber(frz) or spec.frz end

        local px, py = block:match("\\pos%(%s*([%-%d%.]+)%s*,%s*([%-%d%.]+)%s*%)")
        if px and py then
            spec.pos_x = tonumber(px) or spec.pos_x
            spec.pos_y = tonumber(py) or spec.pos_y
            spec.move = nil
        end

        local mx1, my1, mx2, my2, mt1, mt2 = block:match(
            "\\move%(%s*([%-%d%.]+)%s*,%s*([%-%d%.]+)%s*,%s*([%-%d%.]+)%s*,%s*([%-%d%.]+)%s*,?%s*([%d%.]*)%s*,?%s*([%d%.]*)%s*%)"
        )
        if mx1 and my1 and mx2 and my2 then
            local mv = { tonumber(mx1), tonumber(my1), tonumber(mx2), tonumber(my2) }
            if mt1 ~= "" and mt2 ~= "" then
                mv[5] = tonumber(mt1)
                mv[6] = tonumber(mt2)
            end
            spec.move = mv
            spec.pos_x = tonumber(mx1) or spec.pos_x
            spec.pos_y = tonumber(my1) or spec.pos_y
        end

        local f1, f2 = block:match("\\fad%(%s*(%d+)%s*,%s*(%d+)%s*%)")
        if f1 and f2 then
            spec.fad = { tonumber(f1), tonumber(f2) }
        end
    end

    -- Strip override blocks while keeping \N line breaks intact
    local clean_text = raw_text:gsub("{.-}", "")
    spec.text = clean_text
    return spec
end

local function is_abs_path(p)
    if not p or p == "" then return false end
    if IS_WINDOWS then
        return p:match("^%a:[/\\]") ~= nil or p:match("^\\\\") ~= nil
    end
    return p:sub(1, 1) == "/"
end

local function get_video_info(active_line)
    local video_file = ""
    local video_position = nil
    local video_time_ms = active_line and active_line.start_time or 0

    if aegisub.project_properties then
        local ok, props = pcall(aegisub.project_properties)
        if ok and type(props) == "table" then
            if type(props.video_file) == "string" and props.video_file ~= "" then
                video_file = props.video_file
                if not is_abs_path(video_file) and aegisub.decode_path then
                    local ok_d, script_dir = pcall(aegisub.decode_path, "?script")
                    if ok_d and script_dir and script_dir ~= "" then
                        local sep = IS_WINDOWS and "\\" or "/"
                        video_file = script_dir .. sep .. video_file
                    end
                end
            end
            if type(props.video_position) == "number" and props.video_position >= 0 then
                video_position = math.floor(props.video_position)
                if aegisub.ms_from_frame then
                    local ok_m, ms = pcall(aegisub.ms_from_frame, video_position)
                    if ok_m and type(ms) == "number" then
                        video_time_ms = ms
                    end
                end
            end
        end
    end

    return video_file, video_position, video_time_ms
end

-- ---------------------------------------------------------------------------
-- Worker Invocation & ASS Line Insertion
-- ---------------------------------------------------------------------------
local function build_worker_command(worker_path, payload_path)
    local lower = worker_path:lower()
    local is_py = lower:sub(-3) == ".py"
    if IS_WINDOWS then
        if is_py then
            -- Use pythonw to avoid console window behind Tkinter GUI
            return 'pythonw ' .. shell_quote(worker_path) .. ' --aegisub ' .. shell_quote(payload_path)
        end
        return '"' .. shell_quote(worker_path) .. ' --aegisub ' .. shell_quote(payload_path) .. '"'
    else
        if is_py then
            return 'python3 ' .. shell_quote(worker_path) .. ' --aegisub ' .. shell_quote(payload_path)
        end
        return shell_quote(worker_path) .. ' --aegisub ' .. shell_quote(payload_path)
    end
end

local function apply_result_to_subs(subs, result)
    if type(result) ~= "table" or result.applied ~= true or type(result.results) ~= "table" then
        return 0
    end

    -- Sort descending by line_index so insertions never shift earlier indices
    local items = {}
    for _, entry in ipairs(result.results) do
        if type(entry.line_index) == "number" and type(entry.generated_lines) == "table" then
            items[#items + 1] = entry
        end
    end
    table.sort(items, function(a, b) return a.line_index > b.line_index end)

    local total_inserted = 0
    for _, entry in ipairs(items) do
        local idx = entry.line_index
        local orig = subs[idx]
        if orig and orig.class == "dialogue" then
            -- Comment out original guide line
            orig.comment = true
            subs[idx] = orig

            -- Insert generated layers directly above guide line in order
            local gen_lines = entry.generated_lines
            for i = #gen_lines, 1, -1 do
                local gl = gen_lines[i]
                local nl = {}
                for k, v in pairs(orig) do nl[k] = v end
                nl.comment = false
                nl.layer = tonumber(gl.layer) or 0
                nl.effect = gl.effect or ""
                nl.text = gl.text or ""
                subs.insert(idx, nl)
                total_inserted = total_inserted + 1
            end
        end
    end
    return total_inserted
end

local function run_bevel_studio(subs, sel, active_line_idx)
    if not sel or #sel == 0 then
        aegisub.dialog.display(
            { { class = "label", x = 0, y = 0, label = "Please select at least one dialogue line." } },
            { "OK" }
        )
        return
    end

    local cfg = load_config()
    local worker_path = cfg.worker_path or ""
    local play_res_x, play_res_y, styles = collect_script_meta(subs)

    -- Collect selected dialogue lines (active line first if in selection)
    local line_specs = {}
    local active_spec = nil
    for _, idx in ipairs(sel) do
        local ln = subs[idx]
        if ln and ln.class == "dialogue" then
            local spec = parse_line_spec(ln, idx, play_res_x, play_res_y, styles)
            if idx == active_line_idx and not active_spec then
                active_spec = spec
                table.insert(line_specs, 1, spec)
            else
                line_specs[#line_specs + 1] = spec
            end
        end
    end
    if #line_specs == 0 then
        aegisub.dialog.display(
            { { class = "label", x = 0, y = 0, label = "No dialogue lines found in selection." } },
            { "OK" }
        )
        return
    end
    active_spec = line_specs[1]

    local video_file, video_position, video_time_ms = get_video_info(active_spec)
    local video_status = (video_file ~= "") and ("Video frame detected (pos " .. tostring(video_position or 0) .. ")") or "No video loaded (grid preview)"

    -- Launcher dialog loop (so "Browse..." updates worker_path and re-opens)
    while true do
        local dialog_cfg = {
            {
                class = "label", x = 0, y = 0, width = 4, height = 1,
                label = "Path to bevel_worker.py (or compiled bevel_worker executable):",
            },
            {
                class = "edit", name = "worker_path", x = 0, y = 1, width = 4, height = 1,
                text = worker_path,
            },
            {
                class = "label", x = 0, y = 2, width = 4, height = 1,
                label = string.format("Selected lines: %d   |   PlayRes: %dx%d   |   %s", #line_specs, play_res_x, play_res_y, video_status),
            },
        }
        local buttons = { "Launch Bevel & Emboss Studio", "Browse...", "Cancel" }
        local btn, results = aegisub.dialog.display(dialog_cfg, buttons, { ok = "Launch Bevel & Emboss Studio", cancel = "Cancel" })

        if not btn or btn == "Cancel" then
            if results and results.worker_path and results.worker_path ~= "" then
                save_config({ worker_path = results.worker_path })
            end
            return
        end

        worker_path = (results and results.worker_path) or worker_path
        if btn == "Browse..." then
            local start_dir = dirname(worker_path)
            local picked = aegisub.dialog.open(
                "Select bevel_worker.py or compiled executable",
                "",
                start_dir,
                "Bevel Worker (*.py;*.exe;*)|*.py;*.exe;*|All Files (*.*)|*.*",
                false,
                true
            )
            if picked and picked ~= "" then
                worker_path = picked
                save_config({ worker_path = worker_path })
            end
        elseif btn == "Launch Bevel & Emboss Studio" then
            if worker_path == "" then
                aegisub.dialog.display(
                    { { class = "label", x = 0, y = 0, label = "Please specify or browse to bevel_worker.py / executable first." } },
                    { "OK" }
                )
            else
                save_config({ worker_path = worker_path })
                break
            end
        end
    end

    -- Write temporary payload JSON and invoke worker
    local tmp_dir = get_temp_dir()
    local sep = IS_WINDOWS and "\\" or "/"
    local stamp = tostring(os.time()) .. "_" .. tostring(math.random(1000, 9999))
    local payload_path = tmp_dir .. sep .. "bevel_payload_" .. stamp .. ".json"
    local output_path = tmp_dir .. sep .. "bevel_output_" .. stamp .. ".json"

    local payload = {
        play_res_x = play_res_x,
        play_res_y = play_res_y,
        video_file = video_file,
        video_position = video_position,
        video_time_ms = video_time_ms,
        output_path = output_path,
        lines = line_specs,
    }

    local ok_w, err_w = write_file(payload_path, json.encode(payload))
    if not ok_w then
        aegisub.dialog.display(
            { { class = "label", x = 0, y = 0, label = "Failed to write temp payload: " .. tostring(err_w) } },
            { "OK" }
        )
        return
    end

    local cmd = build_worker_command(worker_path, payload_path)
    local ret = os.execute(cmd)
    if not exec_ok(ret) and IS_WINDOWS and worker_path:lower():sub(-3) == ".py" then
        -- Fallback to python if pythonw is unavailable
        local fallback_cmd = 'python ' .. shell_quote(worker_path) .. ' --aegisub ' .. shell_quote(payload_path)
        os.execute(fallback_cmd)
    end

    local out_raw = read_file(output_path)
    os.remove(payload_path)
    os.remove(output_path)

    if not out_raw or out_raw == "" then
        return
    end

    local result, err_j = json.decode(out_raw)
    if err_j or type(result) ~= "table" then
        aegisub.dialog.display(
            { { class = "label", x = 0, y = 0, label = "Invalid output JSON from bevel worker: " .. tostring(err_j) } },
            { "OK" }
        )
        return
    end

    if result.applied == true then
        local inserted = apply_result_to_subs(subs, result)
        if inserted > 0 then
            aegisub.set_undo_point("3D Bevel & Emboss")
        end
    end
end

-- Export helpers for unit testing without affecting Aegisub registration
_G.__BEVEL_EMBOSS_TEST__ = {
    json = json,
    get_config_path = get_config_path,
    load_config = load_config,
    save_config = save_config,
    ass_color_to_hex = ass_color_to_hex,
    collect_script_meta = collect_script_meta,
    parse_line_spec = parse_line_spec,
    build_worker_command = build_worker_command,
    apply_result_to_subs = apply_result_to_subs,
}

if aegisub and aegisub.register_macro then
    aegisub.register_macro(script_name, script_description, run_bevel_studio)
end
