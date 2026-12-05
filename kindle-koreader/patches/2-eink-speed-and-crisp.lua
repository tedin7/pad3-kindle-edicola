-- E-ink speed & "crisp ink-on-paper" visual polish for Kindle KOReader.
-- Applied once (respects future manual tweaks in KOReader settings).
-- Rollback: delete this patch file.

local marker = "eink_speed_and_crisp_v1"
if G_reader_settings:isTrue(marker) then return end

-- 1. Snappy UI with zero black flashes when navigating Home, Edicola RSS, menus & keyboard
G_reader_settings:saveSetting("flash_ui", false)
G_reader_settings:saveSetting("flash_keyboard", false)
G_reader_settings:saveSetting("avoid_flashing_ui", true)
G_reader_settings:saveSetting("low_pan_rate", false)

-- 2. Crisp "ink-on-paper" default typography for new books & RSS articles
G_reader_settings:saveSetting("cre_font", "Bookerly")
G_reader_settings:saveSetting("copt_font_gamma", 20)
G_reader_settings:saveSetting("copt_font_base_weight", 0.5)
G_reader_settings:saveSetting("copt_font_hinting", 2)
G_reader_settings:saveSetting("copt_font_kerning", 3)

-- 3. Smart e-ink refresh: rare flashes on text, clean refresh on charts/images & new Digest articles
G_reader_settings:saveSetting("full_refresh_count", 12)
G_reader_settings:saveSetting("refresh_on_pages_with_images", true)
G_reader_settings:saveSetting("refresh_on_chapter_boundaries", true)
G_reader_settings:saveSetting("no_refresh_on_second_chapter_page", true)

G_reader_settings:saveSetting(marker, true)
G_reader_settings:flush()
