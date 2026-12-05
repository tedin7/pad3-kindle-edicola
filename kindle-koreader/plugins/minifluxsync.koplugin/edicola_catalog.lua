--[[--
Fast RSS Catalog & Books Metadata helper for Kindle KOReader.
Reads /mnt/us/RSS/_catalog.json (written by Proxmox) with mtime-keyed RAM caching
(<1ms on repeat reads!), plus automatic offline filesystem fallback.
--]]--

local JSON = require("json")
local lfs = require("libs/libkoreader-lfs")
local ReadHistory = require("readhistory")

local Catalog = {}

Catalog.BOOKS_DIR = "/mnt/us/Books"
Catalog.RSS_DIRS = { "/mnt/us/RSS", "/mnt/us/Books/RSS" }

local BOOK_EXTS = {
    epub = true, pdf = true, mobi = true, azw3 = true,
    fb2 = true, cbz = true, cbr = true, djvu = true, txt = true,
}

-- In-memory mtime cache so opening Home or switching RSS filters takes ~1ms (zero disk thrash)
local mem_cache = {
    path = nil,
    mtime = nil,
    size = nil,
    data = nil,
}

local function fileExists(path)
    if not path then return false end
    local attr = lfs.attributes(path)
    return attr and attr.mode == "file"
end

local function dirExists(path)
    if not path then return false end
    local attr = lfs.attributes(path)
    return attr and attr.mode == "directory"
end

local function readFile(path)
    local f = io.open(path, "r")
    if not f then return nil end
    local s = f:read("*a")
    f:close()
    return s
end

function Catalog.invalidate()
    mem_cache.path = nil
    mem_cache.mtime = nil
    mem_cache.size = nil
    mem_cache.data = nil
end

function Catalog.removeFromCache(entry_id, local_path)
    if not (mem_cache.data and mem_cache.data.articles) then return end
    local out = {}
    for _, a in ipairs(mem_cache.data.articles) do
        local match_id = entry_id and a.id and tonumber(a.id) == tonumber(entry_id)
        local match_path = local_path and a.path == local_path
        if not match_id and not match_path then
            table.insert(out, a)
        end
    end
    mem_cache.data.articles = out
end

function Catalog.updateStarInCache(entry_id, starred)
    if not (mem_cache.data and mem_cache.data.articles and entry_id) then return end
    for _, a in ipairs(mem_cache.data.articles) do
        if a.id and tonumber(a.id) == tonumber(entry_id) then
            a.starred = starred
        end
    end
end

function Catalog.findNextArticle(current_path, current_id)
    local data = Catalog.load()
    local articles = (data and data.articles) or {}
    if #articles == 0 then return nil end

    local cur_idx = nil
    local cur_cat = nil
    for i, a in ipairs(articles) do
        local match_id = current_id and a.id and tonumber(a.id) == tonumber(current_id)
        local match_path = current_path and a.path == current_path
        if match_id or match_path then
            cur_idx = i
            cur_cat = a.category
            break
        end
    end

    local function isOtherValid(a)
        if not (a and a.path and fileExists(a.path)) then return false end
        if current_path and a.path == current_path then return false end
        if current_id and a.id and tonumber(a.id) == tonumber(current_id) then return false end
        return true
    end

    -- 1. Prefer next unread article in the SAME category right after current_idx
    if cur_idx and cur_cat then
        for i = cur_idx + 1, #articles do
            if articles[i].category == cur_cat and isOtherValid(articles[i]) then
                return articles[i]
            end
        end
        for i = 1, cur_idx - 1 do
            if articles[i].category == cur_cat and isOtherValid(articles[i]) then
                return articles[i]
            end
        end
    end

    -- 2. Fallback: next unread article overall
    local start_i = cur_idx and (cur_idx + 1) or 1
    for i = start_i, #articles do
        if isOtherValid(articles[i]) then return articles[i] end
    end
    for i = 1, math.min(#articles, start_i - 1) do
        if isOtherValid(articles[i]) then return articles[i] end
    end
    return nil
end

function Catalog.getRssDir()
    for _, d in ipairs(Catalog.RSS_DIRS) do
        if dirExists(d) then return d end
    end
    return Catalog.RSS_DIRS[1]
end

function Catalog.countBooks()
    local n = 0
    if not dirExists(Catalog.BOOKS_DIR) then return 0 end
    for name in lfs.dir(Catalog.BOOKS_DIR) do
        if name ~= "." and name ~= ".." and name ~= "RSS" and not name:match("%.sdr$") then
            local full = Catalog.BOOKS_DIR .. "/" .. name
            local attr = lfs.attributes(full)
            if attr and attr.mode == "file" then
                local ext = name:match("%.([^%.]+)$")
                if ext and BOOK_EXTS[ext:lower()] then
                    n = n + 1
                end
            end
        end
    end
    return n
end

function Catalog.getLastRead()
    if not (ReadHistory and ReadHistory.hist) then return nil end
    for _, entry in ipairs(ReadHistory.hist) do
        if entry and entry.file and fileExists(entry.file) then
            local fname = entry.file:match("([^/]+)$") or entry.file
            local clean = fname:gsub("%.epub$", ""):gsub("%.pdf$", ""):gsub("%s*%[mf%d+%]$", "")
            local is_rss = entry.file:find("/RSS/", 1, true) ~= nil
            return {
                file = entry.file,
                title = clean,
                is_rss = is_rss,
            }
        end
    end
    return nil
end

local function scanOffline(rss_dir)
    local digests = {}
    local articles = {}
    if not dirExists(rss_dir) then
        return { version = 1, rss_dir = rss_dir, digests = digests, articles = articles }
    end

    for sub in lfs.dir(rss_dir) do
        if sub ~= "." and sub ~= ".." and not sub:match("^%.") then
            local sub_path = rss_dir .. "/" .. sub
            local sattr = lfs.attributes(sub_path)
            if sattr and sattr.mode == "directory" and not sub:match("%.sdr$") then
                for fname in lfs.dir(sub_path) do
                    if fname:match("%.epub$") then
                        local full = sub_path .. "/" .. fname
                        if sub == "_Edizione Quotidiana" then
                            local date_s = fname:match("Rassegna %- (%d%d%d%d%-%d%d%-%d%d)") or fname:gsub("%.epub$", "")
                            table.insert(digests, {
                                date = date_s,
                                title = fname:gsub("%.epub$", ""),
                                articles = 0,
                                total_mins = 0,
                                percent = 0,
                                complete = false,
                                path = full,
                            })
                        else
                            local starred = fname:find("★", 1, true) ~= nil
                            local clean = fname:gsub("^★%s*", ""):gsub("%.epub$", "")
                            local eid_s = clean:match("%[mf(%d+)%]$")
                            clean = clean:gsub("%s*%[mf%d+%]$", "")
                            local pub, rest = clean:match("^(%d%d%d%d%-%d%d%-%d%d)%s+%-%s+(.+)$")
                            if not rest then
                                pub = ""
                                rest = clean
                            end
                            local feed, title = rest:match("^([^%-]+)%s+%-%s+(.+)$")
                            if not title then
                                feed = sub
                                title = rest
                            else
                                feed = feed:gsub("%s+$", "")
                            end
                            table.insert(articles, {
                                id = eid_s and tonumber(eid_s) or nil,
                                title = title,
                                feed = feed,
                                category = sub,
                                published = pub,
                                published_ts = pub,
                                reading_time = 0,
                                starred = starred,
                                percent = 0,
                                rel_path = sub .. "/" .. fname,
                                path = full,
                            })
                        end
                    end
                end
            end
        end
    end

    table.sort(digests, function(a, b) return (a.date or "") > (b.date or "") end)
    table.sort(articles, function(a, b)
        if (a.published_ts or "") ~= (b.published_ts or "") then
            return (a.published_ts or "") > (b.published_ts or "")
        end
        return (a.id or 0) > (b.id or 0)
    end)

    return {
        version = 1,
        rss_dir = rss_dir,
        digests = digests,
        articles = articles,
    }
end

function Catalog.load(force_reload)
    local rss_dir = Catalog.getRssDir()
    local cat_file = rss_dir .. "/_catalog.json"
    local attr = lfs.attributes(cat_file)
    if attr and attr.mode == "file" then
        if not force_reload and mem_cache.data
            and mem_cache.path == cat_file
            and mem_cache.mtime == attr.modification
            and mem_cache.size == attr.size then
            return mem_cache.data
        end
        local raw = readFile(cat_file)
        if raw and raw ~= "" then
            local ok, data = pcall(JSON.decode, raw)
            if ok and type(data) == "table" and type(data.articles) == "table" then
                data.digests = data.digests or {}
                mem_cache.path = cat_file
                mem_cache.mtime = attr.modification
                mem_cache.size = attr.size
                mem_cache.data = data
                return data
            end
        end
    end
    return scanOffline(rss_dir)
end

return Catalog
