-- Native KOReader sleep-image setup. No KindleOS files or services are changed.
local marker = "kindle_workflow_sleep_20261004"
if G_reader_settings:isTrue(marker) then return end
local Device = require("device")
if not Device:supportsScreensaver() then return end
G_reader_settings:saveSetting("screensaver_type", "random_image")
G_reader_settings:saveSetting("screensaver_dir", "/mnt/us/screensavers/space/paper")
G_reader_settings:saveSetting("screensaver_img_background", "white")
G_reader_settings:saveSetting("screensaver_show_message", false)
G_reader_settings:saveSetting("screensaver_stretch_images", false)
G_reader_settings:saveSetting(marker, true)
G_reader_settings:flush()
