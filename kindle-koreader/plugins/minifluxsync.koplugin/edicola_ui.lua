--[[--
Minimalist E-Ink Home Launcher ("Libri" / "Edicola RSS") and Native Edicola RSS App
for Kindle KOReader.
--]]--

local Blitbuffer = require("ffi/blitbuffer")
local Button = require("ui/widget/button")
local ButtonDialog = require("ui/widget/buttondialog")
local CenterContainer = require("ui/widget/container/centercontainer")
local Device = require("device")
local Font = require("ui/font")
local FrameContainer = require("ui/widget/container/framecontainer")
local Geom = require("ui/geometry")
local GestureRange = require("ui/gesturerange")
local HorizontalGroup = require("ui/widget/horizontalgroup")
local HorizontalSpan = require("ui/widget/horizontalspan")
local InfoMessage = require("ui/widget/infomessage")
local InputContainer = require("ui/widget/container/inputcontainer")
local LeftContainer = require("ui/widget/container/leftcontainer")
local LineWidget = require("ui/widget/linewidget")
local Menu = require("ui/widget/menu")
local TextWidget = require("ui/widget/textwidget")
local UIManager = require("ui/uimanager")
local VerticalGroup = require("ui/widget/verticalgroup")
local VerticalSpan = require("ui/widget/verticalspan")
local Screen = Device.screen
local _ = require("gettext")

local Catalog = require("edicola_catalog")

local EdicolaUI = {}

-- Reusable crisp e-ink touch card with title + subtitle
local TapCard = InputContainer:extend{
    title = "",
    subtitle = "",
    width = 400,
    bordersize = 2,
    radius = 12,
    inverted = false,
    callback = nil,
}

function TapCard:init()
    local pad_v = Screen:scaleBySize(14)
    local pad_h = Screen:scaleBySize(18)
    local bsize = Screen:scaleBySize(self.bordersize)
    local inner_w = self.width - pad_h * 2 - bsize * 2
    local fg = self.inverted and Blitbuffer.COLOR_WHITE or Blitbuffer.COLOR_BLACK
    local sub_fg = self.inverted and Blitbuffer.COLOR_LIGHT_GRAY or Blitbuffer.COLOR_DARK_GRAY
    local bg = self.inverted and Blitbuffer.COLOR_BLACK or Blitbuffer.COLOR_WHITE

    local lines = VerticalGroup:new{
        align = "left",
        TextWidget:new{
            text = self.title,
            face = Font:getFace("tfont", 24),
            fgcolor = fg,
            max_width = inner_w,
        },
    }
    if self.subtitle and self.subtitle ~= "" then
        table.insert(lines, VerticalSpan:new{ width = Screen:scaleBySize(4) })
        table.insert(lines, TextWidget:new{
            text = self.subtitle,
            face = Font:getFace("smallinfofont", 18),
            fgcolor = sub_fg,
            max_width = inner_w,
        })
    end

    local lines_h = lines:getSize().h
    local fixed_content = LeftContainer:new{
        dimen = Geom:new{ w = inner_w, h = lines_h },
        lines,
    }

    local frame = FrameContainer:new{
        bordersize = bsize,
        color = Blitbuffer.COLOR_BLACK,
        background = bg,
        radius = Screen:scaleBySize(self.radius),
        padding_top = pad_v,
        padding_bottom = pad_v,
        padding_left = pad_h,
        padding_right = pad_h,
        fixed_content,
    }
    self[1] = frame
    local sz = frame:getSize()
    self.dimen = Geom:new{ x = 0, y = 0, w = sz.w, h = sz.h }
    self.ges_events = {
        TapCard = {
            GestureRange:new{
                ges = "tap",
                range = function() return self.dimen end,
            },
        },
    }
end

function TapCard:paintTo(bb, x, y)
    self.dimen.x = x
    self.dimen.y = y
    if self[1] then
        self[1]:paintTo(bb, x, y)
    end
end

function TapCard:onTapCard()
    if self.callback then
        self.callback()
    end
    return true
end

-- Full-screen Home Launcher Widget
local HomeScreen = InputContainer:extend{
    covers_fullscreen = true,
    plugin = nil,
}

local function formatItalianDate()
    local days = { "Domenica", "Lunedì", "Martedì", "Mercoledì", "Giovedì", "Venerdì", "Sabato" }
    local months = { "Gen", "Feb", "Mar", "Apr", "Mag", "Giu", "Lug", "Ago", "Set", "Ott", "Nov", "Dic" }
    local t = os.date("*t")
    if not t then return "" end
    return string.format("%s %d %s  ·  %02d:%02d", days[t.wday] or "", t.day or 1, months[t.month] or "", t.hour or 0, t.min or 0)
end

local function getBatteryText()
    local ok, pct = pcall(function()
        local pd = Device:getPowerDevice()
        return pd and pd:getCapacity()
    end)
    if ok and pct then
        return string.format("Batteria %d%%", tonumber(pct) or 0)
    end
    return ""
end

function HomeScreen:init()
    local sw = Screen:getWidth()
    local sh = Screen:getHeight()
    local margin = Screen:scaleBySize(26)
    local content_w = sw - margin * 2

    self.dimen = Geom:new{ x = 0, y = 0, w = sw, h = sh }

    local cat = Catalog.load()
    local n_books = Catalog.countBooks()
    local last = Catalog.getLastRead()
    local n_articles = #(cat.articles or {})
    local latest_digest = (cat.digests and cat.digests[1]) or nil

    -- Count distinct feeds
    local feeds_seen = {}
    local n_feeds = 0
    for _, a in ipairs(cat.articles or {}) do
        if a.feed and not feeds_seen[a.feed] then
            feeds_seen[a.feed] = true
            n_feeds = n_feeds + 1
        end
    end

    -- Top status bar
    local date_txt = TextWidget:new{
        text = formatItalianDate(),
        face = Font:getFace("smallinfofont", 17),
        fgcolor = Blitbuffer.COLOR_DARK_GRAY,
    }
    local bat_txt = TextWidget:new{
        text = getBatteryText(),
        face = Font:getFace("smallinfofont", 17),
        fgcolor = Blitbuffer.COLOR_DARK_GRAY,
    }
    local close_btn = Button:new{
        text = " × ",
        bordersize = 1,
        radius = Screen:scaleBySize(8),
        padding = Screen:scaleBySize(8),
        text_font_size = 22,
        callback = function()
            UIManager:close(self)
        end,
        show_parent = self,
    }
    local status_gap = math.max(Screen:scaleBySize(8), content_w - date_txt:getSize().w - bat_txt:getSize().w - close_btn:getSize().w - Screen:scaleBySize(14))
    local top_bar = HorizontalGroup:new{
        align = "center",
        date_txt,
        HorizontalSpan:new{ width = status_gap },
        bat_txt,
        HorizontalSpan:new{ width = Screen:scaleBySize(12) },
        close_btn,
    }

    local cards = VerticalGroup:new{
        align = "center",
        top_bar,
        VerticalSpan:new{ width = Screen:scaleBySize(10) },
        LineWidget:new{
            dimen = Geom:new{ w = content_w, h = Screen:scaleBySize(2) },
            background = Blitbuffer.COLOR_BLACK,
        },
        VerticalSpan:new{ width = Screen:scaleBySize(22) },
        TextWidget:new{
            text = "LA MIA EDICOLA",
            face = Font:getFace("tfont", 30),
            fgcolor = Blitbuffer.COLOR_BLACK,
            max_width = content_w,
        },
        VerticalSpan:new{ width = Screen:scaleBySize(4) },
        TextWidget:new{
            text = "Libri & Rassegna RSS",
            face = Font:getFace("smallinfofont", 18),
            fgcolor = Blitbuffer.COLOR_DARK_GRAY,
            max_width = content_w,
        },
        VerticalSpan:new{ width = Screen:scaleBySize(24) },
    }

    -- Card 1: Continue Reading (primary inverted card if available)
    if last then
        local tag = last.is_rss and "Articolo RSS" or "Libro"
        table.insert(cards, TapCard:new{
            title = "Continua a leggere",
            subtitle = tag .. "  ·  " .. last.title,
            width = content_w,
            inverted = true,
            callback = function()
                UIManager:close(self)
                self.plugin:openDocument(last.file, last.is_rss and "rss" or "books")
            end,
        })
        table.insert(cards, VerticalSpan:new{ width = Screen:scaleBySize(14) })
    end

    -- Card 2: Libri App
    local books_sub = n_books == 1 and "1 libro nella libreria" or string.format("%d libri nella libreria", n_books)
    table.insert(cards, TapCard:new{
        title = "I miei Libri",
        subtitle = books_sub .. "  ·  Vista copertine pulita",
        width = content_w,
        callback = function()
            UIManager:close(self)
            self.plugin:openBooksApp()
        end,
    })
    table.insert(cards, VerticalSpan:new{ width = Screen:scaleBySize(14) })

    -- Card 3: Edicola RSS App
    local rss_sub
    if n_articles > 0 then
        rss_sub = string.format("%d articoli pronti  ·  %d fonti attive", n_articles, n_feeds)
    else
        rss_sub = "Nessun articolo locale  ·  Tocca per sincronizzare"
    end
    table.insert(cards, TapCard:new{
        title = "Edicola RSS",
        subtitle = rss_sub,
        width = content_w,
        callback = function()
            UIManager:close(self)
            self.plugin:openRssApp()
        end,
    })
    table.insert(cards, VerticalSpan:new{ width = Screen:scaleBySize(14) })

    -- Card 4: Daily Newspaper Digest
    local digest_sub
    if latest_digest then
        local meta = {}
        if (latest_digest.articles or 0) > 0 then
            table.insert(meta, string.format("%d articoli", latest_digest.articles))
        end
        if (latest_digest.total_mins or 0) > 0 then
            table.insert(meta, string.format("~%d min", latest_digest.total_mins))
        end
        if (latest_digest.percent or 0) > 0.02 then
            table.insert(meta, string.format("%d%% letto", math.floor(latest_digest.percent * 100)))
        end
        local meta_s = #meta > 0 and ("  ·  " .. table.concat(meta, " · ")) or ""
        digest_sub = (latest_digest.title or "Edizione di oggi") .. meta_s
    else
        digest_sub = "Nessuna rassegna locale  ·  Tocca per generarla ora"
    end
    table.insert(cards, TapCard:new{
        title = "Rassegna del Giorno",
        subtitle = digest_sub,
        width = content_w,
        callback = function()
            UIManager:close(self)
            if latest_digest and latest_digest.path then
                self.plugin:openDocument(latest_digest.path, "rss")
            else
                self.plugin:triggerDaily(function()
                    self.plugin:showHomeLauncher()
                end)
            end
        end,
    })

    table.insert(cards, VerticalSpan:new{ width = Screen:scaleBySize(22) })

    -- Bottom action row: Sync RSS + File Manager
    local half_gap = Screen:scaleBySize(12)
    local half_w = math.floor((content_w - half_gap) / 2)
    local bottom_row = HorizontalGroup:new{
        align = "center",
        Button:new{
            text = _("Sincronizza RSS"),
            width = half_w,
            bordersize = Screen:scaleBySize(1),
            radius = Screen:scaleBySize(10),
            padding = Screen:scaleBySize(12),
            text_font_size = 19,
            callback = function()
                self.plugin:triggerSync(function()
                    UIManager:close(self)
                    self.plugin:showHomeLauncher()
                end)
            end,
            show_parent = self,
        },
        HorizontalSpan:new{ width = half_gap },
        Button:new{
            text = _("Cartelle"),
            width = half_w,
            bordersize = Screen:scaleBySize(1),
            radius = Screen:scaleBySize(10),
            padding = Screen:scaleBySize(12),
            text_font_size = 19,
            callback = function()
                UIManager:close(self)
                self.plugin:openBooksApp(true)
            end,
            show_parent = self,
        },
    }
    table.insert(cards, bottom_row)

    self[1] = FrameContainer:new{
        width = sw,
        height = sh,
        bordersize = 0,
        background = Blitbuffer.COLOR_WHITE,
        padding_top = Screen:scaleBySize(16),
        padding_left = margin,
        padding_right = margin,
        padding_bottom = Screen:scaleBySize(16),
        cards,
    }
end

function HomeScreen:onCloseWidget()
    UIManager:setDirty(nil, "full")
end

-- Build Native Full-Screen Edicola RSS App using KOReader Menu widget
function EdicolaUI.showHome(plugin)
    local hs = HomeScreen:new{ plugin = plugin }
    UIManager:show(hs)
    return hs
end

function EdicolaUI.showRssApp(plugin, initial_mode, initial_filter)
    local mode = initial_mode or "all" -- "all" | "categories" | "feeds" | "starred" | "digests" | "by_cat" | "by_feed"
    local filter_val = initial_filter
    local catalog = Catalog.load()
    local menu_widget

    local function formatRightMeta(art)
        local parts = {}
        if art.feed and art.feed ~= "" then
            table.insert(parts, art.feed)
        end
        if (art.reading_time or 0) > 0 then
            table.insert(parts, string.format("%dm", art.reading_time))
        end
        if (art.percent or 0) >= 0.05 then
            table.insert(parts, string.format("%d%%", math.floor(art.percent * 100)))
        end
        return table.concat(parts, " · ")
    end

    local function buildView()
        local items = {}
        local title = "Edicola RSS"
        local articles = catalog.articles or {}
        local digests = catalog.digests or {}

        -- Always include top quick-navigation rows on main "all" screen
        if mode == "all" then
            title = string.format("Edicola RSS  ·  %d articoli", #articles)
            if digests[1] then
                local d = digests[1]
                local dmeta = {}
                if (d.articles or 0) > 0 then table.insert(dmeta, d.articles .. " art.") end
                if (d.total_mins or 0) > 0 then table.insert(dmeta, "~" .. d.total_mins .. "m") end
                table.insert(items, {
                    text = "☀  " .. (d.title or "Rassegna di oggi"),
                    mandatory = #dmeta > 0 and table.concat(dmeta, " · ") or "Oggi",
                    bold = true,
                    kind = "open_file",
                    path = d.path,
                })
            else
                table.insert(items, {
                    text = "☀  Genera Rassegna del Giorno",
                    mandatory = "Nuova",
                    bold = true,
                    kind = "daily",
                })
            end
            table.insert(items, {
                text = "≡  Sfoglia per Categoria  /  Fonte  /  Preferiti",
                mandatory = "Filtri",
                bold = true,
                kind = "picker",
            })
            table.insert(items, {
                text = "↻  Sincronizza ora con Miniflux",
                mandatory = "Sync",
                bold = true,
                kind = "sync",
            })
            for _, a in ipairs(articles) do
                local prefix = a.starred and "★ " or ""
                table.insert(items, {
                    text = prefix .. (a.title or "Articolo"),
                    mandatory = formatRightMeta(a),
                    kind = "article",
                    article = a,
                    path = a.path,
                })
            end
        elseif mode == "categories" then
            title = "Edicola RSS  ·  Categorie"
            table.insert(items, { text = "← Tutti gli articoli", mandatory = tostring(#articles), bold = true, kind = "switch", target_mode = "all" })
            local counts = {}
            local order = {}
            for _, a in ipairs(articles) do
                local c = a.category or "Generale"
                if not counts[c] then
                    counts[c] = 0
                    table.insert(order, c)
                end
                counts[c] = counts[c] + 1
            end
            table.sort(order)
            for _, c in ipairs(order) do
                table.insert(items, {
                    text = c,
                    mandatory = string.format("%d art.", counts[c]),
                    kind = "switch",
                    target_mode = "by_cat",
                    target_filter = c,
                })
            end
        elseif mode == "feeds" then
            title = "Edicola RSS  ·  Fonti"
            table.insert(items, { text = "← Tutti gli articoli", mandatory = tostring(#articles), bold = true, kind = "switch", target_mode = "all" })
            local counts = {}
            local order = {}
            for _, a in ipairs(articles) do
                local f = a.feed or "RSS"
                if not counts[f] then
                    counts[f] = 0
                    table.insert(order, f)
                end
                counts[f] = counts[f] + 1
            end
            table.sort(order)
            for _, f in ipairs(order) do
                table.insert(items, {
                    text = f,
                    mandatory = string.format("%d art.", counts[f]),
                    kind = "switch",
                    target_mode = "by_feed",
                    target_filter = f,
                })
            end
        elseif mode == "starred" then
            title = "Edicola RSS  ·  ★ Preferiti"
            table.insert(items, { text = "← Tutti gli articoli", mandatory = tostring(#articles), bold = true, kind = "switch", target_mode = "all" })
            for _, a in ipairs(articles) do
                if a.starred then
                    table.insert(items, {
                        text = "★ " .. (a.title or "Articolo"),
                        mandatory = formatRightMeta(a),
                        kind = "article",
                        article = a,
                        path = a.path,
                    })
                end
            end
        elseif mode == "digests" then
            title = "Edicola RSS  ·  Rassegne Quotidiane"
            table.insert(items, { text = "← Tutti gli articoli", mandatory = tostring(#articles), bold = true, kind = "switch", target_mode = "all" })
            table.insert(items, { text = "☀  Genera nuova Rassegna di oggi", mandatory = "Crea", bold = true, kind = "daily" })
            for _, d in ipairs(digests) do
                local dmeta = {}
                if (d.articles or 0) > 0 then table.insert(dmeta, d.articles .. " art.") end
                if (d.total_mins or 0) > 0 then table.insert(dmeta, "~" .. d.total_mins .. "m") end
                table.insert(items, {
                    text = "☀  " .. (d.title or d.date or "Rassegna"),
                    mandatory = table.concat(dmeta, " · "),
                    kind = "open_file",
                    path = d.path,
                })
            end
        elseif mode == "by_cat" then
            local filtered = {}
            for _, a in ipairs(articles) do
                if (a.category or "Generale") == filter_val then
                    table.insert(filtered, a)
                end
            end
            title = string.format("%s  ·  %d articoli", tostring(filter_val), #filtered)
            table.insert(items, { text = "← Categorie", mandatory = "Indietro", bold = true, kind = "switch", target_mode = "categories" })
            for _, a in ipairs(filtered) do
                local prefix = a.starred and "★ " or ""
                table.insert(items, {
                    text = prefix .. (a.title or "Articolo"),
                    mandatory = formatRightMeta(a),
                    kind = "article",
                    article = a,
                    path = a.path,
                })
            end
        elseif mode == "by_feed" then
            local filtered = {}
            for _, a in ipairs(articles) do
                if (a.feed or "RSS") == filter_val then
                    table.insert(filtered, a)
                end
            end
            title = string.format("%s  ·  %d articoli", tostring(filter_val), #filtered)
            table.insert(items, { text = "← Fonti", mandatory = "Indietro", bold = true, kind = "switch", target_mode = "feeds" })
            for _, a in ipairs(filtered) do
                local prefix = a.starred and "★ " or ""
                local rmeta = (a.published or "") .. ((a.reading_time or 0) > 0 and (" · " .. a.reading_time .. "m") or "")
                table.insert(items, {
                    text = prefix .. (a.title or "Articolo"),
                    mandatory = rmeta,
                    kind = "article",
                    article = a,
                    path = a.path,
                })
            end
        end

        return title, items
    end

    local function reloadView(new_mode, new_filter)
        if new_mode then mode = new_mode end
        filter_val = new_filter
        catalog = Catalog.load()
        local new_title, new_items = buildView()
        if menu_widget then
            menu_widget:switchItemTable(new_title, new_items)
        end
    end

    local function showFilterPicker()
        local dlg
        dlg = ButtonDialog:new{
            title = _("Vista Edicola RSS"),
            buttons = {
                {
                    {
                        text = _("Tutti gli articoli (più recenti)"),
                        callback = function() UIManager:close(dlg); reloadView("all") end,
                    },
                },
                {
                    {
                        text = _("Per Categoria"),
                        callback = function() UIManager:close(dlg); reloadView("categories") end,
                    },
                    {
                        text = _("Per Fonte"),
                        callback = function() UIManager:close(dlg); reloadView("feeds") end,
                    },
                },
                {
                    {
                        text = _("★ Preferiti"),
                        callback = function() UIManager:close(dlg); reloadView("starred") end,
                    },
                    {
                        text = _("☀ Rassegne"),
                        callback = function() UIManager:close(dlg); reloadView("digests") end,
                    },
                },
                {
                    {
                        text = _("Torna alla Home (Libri / Edicola)"),
                        callback = function()
                            UIManager:close(dlg)
                            UIManager:close(menu_widget)
                            plugin:showHomeLauncher()
                        end,
                    },
                },
            },
        }
        UIManager:show(dlg)
    end

    local function showArticleActions(item)
        local a = item.article
        if not a then return end
        local dlg
        local star_label = a.starred and _("☆ Rimuovi stellina") or _("★ Metti stellina (Miniflux)")
        local btns = {
            {
                {
                    text = _("Apri articolo"),
                    callback = function()
                        UIManager:close(dlg)
                        UIManager:close(menu_widget)
                        plugin:openDocument(a.path, "rss")
                    end,
                },
            },
        }
        if a.id then
            table.insert(btns, {
                {
                    text = star_label,
                    callback = function()
                        UIManager:close(dlg)
                        plugin:toggleStarById(a.id, function(new_starred)
                            a.starred = new_starred
                            reloadView(mode, filter_val)
                        end)
                    end,
                },
            })
            table.insert(btns, {
                {
                    text = _("✓ Segna letto e rimuovi"),
                    callback = function()
                        UIManager:close(dlg)
                        plugin:markReadById(a.id, a.path, function()
                            reloadView(mode, filter_val)
                        end)
                    end,
                },
            })
        end
        dlg = ButtonDialog:new{
            title = a.title or "Articolo",
            buttons = btns,
        }
        UIManager:show(dlg)
    end

    local init_title, init_items = buildView()
    menu_widget = Menu:new{
        title = init_title,
        item_table = init_items,
        width = Screen:getWidth(),
        height = Screen:getHeight(),
        covers_fullscreen = true,
        is_borderless = true,
        is_popout = false,
        single_line = false,
        multilines_show_more_text = true,
        title_bar_fm_style = true,
        title_bar_left_icon = "home",
        onLeftButtonTap = function()
            UIManager:close(menu_widget)
            plugin:showHomeLauncher()
        end,
        onMenuSelect = function(_, item)
            if not item then return end
            if item.kind == "article" or item.kind == "open_file" then
                if item.path then
                    UIManager:close(menu_widget)
                    plugin:openDocument(item.path, "rss")
                end
            elseif item.kind == "switch" then
                reloadView(item.target_mode, item.target_filter)
            elseif item.kind == "picker" then
                showFilterPicker()
            elseif item.kind == "sync" then
                plugin:triggerSync(function()
                    reloadView(mode, filter_val)
                end)
            elseif item.kind == "daily" then
                plugin:triggerDaily(function()
                    reloadView(mode, filter_val)
                end)
            end
        end,
        onMenuHold = function(_, item)
            if item and item.kind == "article" then
                showArticleActions(item)
                return true
            end
        end,
        close_callback = function()
            UIManager:setDirty(nil, "full")
        end,
    }
    UIManager:show(menu_widget)
    return menu_widget
end

return EdicolaUI
