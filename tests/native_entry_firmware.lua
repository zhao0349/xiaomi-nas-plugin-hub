-- Run on RP05 with its own Lua and official NasPluginCenter implementation.
require 'luci.util'
local json = require 'luci.jsonc'
local nixio = require 'nixio'
local common = require 'luci.function.NasCommon'
local access = {user_id = 'u10001', allowed_users = {'u10001'}}
local descriptor = json.parse(assert(io.open(arg[2])):read('*a'))
local open = io.open
io.open = function(path, mode)
    local value
    if path == '/data/plugin/plugin-hub/native-access.json' then value = access end
    if path == '/data/plugin/plugin-hub/native-entry.json' then value = descriptor end
    if value then return {read = function() return json.stringify(value) end, close = function() end} end
    return open(path, mode)
end
local calls = 0
common.waitExec = function(executable, ...)
    calls = calls + 1
    local args = {...}
    if args[3] == 'list' then
        return 'exited', 0, json.stringify({code = 0, data = {official = {
            install = true, upgrade = false, icon = '/icon/official.png',
            info = {plugin = 'official', name = 'Official', id = 1, system = true},
        }}})
    end
    return 'exited', 0, '{"code":2100}'
end
dofile(arg[1])
io.open = open
local plugins = require 'luci.function.NasPluginCenter'
nixio.setenv('USER', 'u10001'); nixio.setenv('MIUID', '10001'); nixio.setenv('DEV_TYPE', '1')
local list = plugins.plugin_list(nil, true, nil)
assert(list.code == 0 and list.data.pluginhub and list.data.official)
assert(list.data.pluginhub.frontend.url == 'https://localhost:443/plugin/10001/pluginhub/index.html#/')
assert(list.data.pluginhub.removable == false)
assert(plugins.plugin_list(true, nil, nil).data.pluginhub == nil)
assert(plugins.plugin_list(nil, false, nil).data.pluginhub == nil)
local before = calls
local detail = plugins.plugin_control('info', 'pluginhub')
assert(detail.code == 0 and detail.data.info.plugin == 'pluginhub' and calls == before)
assert(detail.data.frontend.url == list.data.pluginhub.frontend.url)
assert(plugins.plugin_control('uninstall', 'pluginhub').code == 2102 and calls == before)
local apps = plugins._get_plugin_list()
local found = false
for _, app in ipairs(apps) do
    if app.plugin == 'pluginhub' then found = app.installed and not app.removable end
end
assert(found)
for _, dev in ipairs({'2', '3', '4'}) do
    nixio.setenv('DEV_TYPE', dev)
    local desktop_count = 0
    for _, app in ipairs(plugins._get_plugin_list()) do
        if app.plugin == 'pluginhub' and not app.removable then desktop_count = desktop_count + 1 end
    end
    local market = plugins.plugin_list(false, nil, nil)
    if market.data.pluginhub.install then desktop_count = desktop_count + 1 end
    assert(desktop_count == 1, 'desktop app and plugin feeds must render one Hub')
    assert(market.data.pluginhub.removable == false)
    assert(plugins.plugin_control('uninstall', 'pluginhub').code == 2102)
end
nixio.setenv('USER', 'u10002'); nixio.setenv('MIUID', '10002')
assert(plugins.plugin_list(nil, nil, nil).data.pluginhub == nil)
assert(plugins.plugin_control('info', 'pluginhub').code == 2100)
before = calls
plugins.plugin_control('update')
assert(calls == before + 1)
print('PASS: firmware lists, detail, app navigation, filters, account isolation, official update delegation')
