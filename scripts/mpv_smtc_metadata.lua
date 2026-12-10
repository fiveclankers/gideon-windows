-- Fix Windows SMTC title reporting for local tracks tagged with service_name (e.g. "Deezer")
-- and apply structured artist/title metadata for Gideon online streams.
-- mpv's media-title property prefers metadata/service_name (intended for DVB channel names)
-- over metadata/title, which causes win32-smtc to publish "Deezer" as the track title.
-- Setting file-local-options/force-media-title scopes the override to the current file only
-- so online streams and subsequent tracks stay clean.

local mp = require("mp")

local function trim(value)
    if type(value) ~= "string" then
        return ""
    end
    return (value:gsub("^%s+", ""):gsub("%s+$", ""))
end

local function from_hex(hex)
    if type(hex) ~= "string" or hex == "" or (#hex % 2) ~= 0 or not hex:match("^[0-9a-fA-F]+$") then
        return ""
    end
    return (hex:gsub("..", function(cc)
        return string.char(tonumber(cc, 16))
    end))
end

local function is_online_source(path)
    if type(path) ~= "string" or path == "" then
        return false
    end
    if path:match("^https?://") then
        return true
    end
    local lower = path:lower():gsub("\\", "/")
    if lower:find("/gideon-win/music/online-cache/", 1, true) then
        return true
    end
    return false
end

local function read_structured_online_opts()
    local opts = mp.get_property_native("script-opts")
    if type(opts) ~= "table" then
        return "", ""
    end
    local artist = trim(from_hex(opts["gideon_online_artist_hex"]))
    if artist == "" then
        artist = trim(opts["gideon_online_artist"] or "")
    end
    local title = trim(from_hex(opts["gideon_online_title_hex"]))
    if title == "" then
        title = trim(opts["gideon_online_title"] or "")
    end
    return artist, title
end

local function apply_online_smtc_metadata(online_artist, online_title)
    if online_artist == "" and online_title == "" then
        return
    end
    if online_artist ~= "" then
        local cur_artist = trim(mp.get_property("metadata/by-key/artist") or "")
        if cur_artist ~= online_artist then
            mp.set_property("metadata/by-key/artist", online_artist)
        end
    end
    if online_title ~= "" then
        local cur_title = trim(mp.get_property("metadata/by-key/title") or "")
        if cur_title ~= online_title then
            mp.set_property("metadata/by-key/title", online_title)
        end
        local cur_media_title = trim(mp.get_property("media-title") or "")
        if cur_media_title ~= online_title then
            mp.set_property("file-local-options/force-media-title", online_title)
        end
    end
end

local function fallback_title_from_filename()
    local stem = trim(mp.get_property("filename/no-ext") or "")
    if stem == "" then
        return ""
    end
    -- Strip leading track numbers like "06 Back In Black" -> "Back In Black"
    local cleaned = trim(stem:gsub("^%d+[%s%.%-_]+", ""))
    if cleaned ~= "" then
        return cleaned
    end
    return stem
end

local function fix_local_media_title()
    local path = mp.get_property("path") or ""
    if path == "" then
        return
    end

    local online_artist, online_title = read_structured_online_opts()
    if online_artist ~= "" or online_title ~= "" then
        apply_online_smtc_metadata(online_artist, online_title)
        return
    end

    if is_online_source(path) then
        return
    end

    local meta = mp.get_property_native("metadata")
    if type(meta) ~= "table" then
        return
    end

    local real_title = ""
    local service_name = ""
    for k, v in pairs(meta) do
        local key = string.lower(tostring(k))
        if key == "title" then
            local candidate = trim(v)
            if candidate ~= "" then
                real_title = candidate
            end
        elseif key == "service_name" then
            local candidate = trim(v)
            if candidate ~= "" then
                service_name = candidate
            end
        end
    end

    local target = real_title
    if target == "" and service_name ~= "" then
        target = fallback_title_from_filename()
    end
    if target == "" then
        return
    end

    local current_media_title = trim(mp.get_property("media-title") or "")
    if service_name ~= "" or current_media_title ~= target then
        mp.set_property("file-local-options/force-media-title", target)
    end
end

mp.register_event("file-loaded", fix_local_media_title)
mp.observe_property("metadata", "native", fix_local_media_title)
