-- Run on RP05 with its own Lua and official NasPluginCenter implementation.
require 'luci.util'
local json = require 'luci.jsonc'
local nixio = require 'nixio'
local common = require 'luci.function.NasCommon'
local access = {user_id = 'u10001', allowed_users = {'u10001'}}
local descriptor = json.parse(assert(io.open(arg[2])):read('*a'))
local projections = arg[3] and json.parse(assert(io.open(arg[3])):read('*a')) or {
    xmhubdockerctl = {
        status = 'running', install = true, enable = true, upgrade = false,
        icon = '/icon/dockerctl.icon',
        frontend = {
            title = 'Docker 控制台', type = 'url', permission = {'admin'}, dev_type = {1, 2, 3, 4},
            url = {{dev_type = {1, 2, 3, 4}, url = '/index.html#/'}}, sortid = 11102, widget = {},
        },
        info = {
            plugin = 'xmhubdockerctl', name = 'Docker 控制台', id = 11102, version = '1.0.0-hub.2',
            system = false, port = '9302', type = 'standard', ext = {admin = true},
        },
    },
}
local open = io.open
io.open = function(path, mode)
    local value
    if path == '/data/plugin/plugin-hub/native-access.json' then value = access end
    if path == '/data/plugin/plugin-hub/native-entry.json' then value = descriptor end
    if path == '/data/plugin/plugin-hub/native-projections.json' then value = projections end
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
local controller = require 'luci.module.plugincenter'
local function desktop_info(key)
    local body = json.stringify({control = 'info', plugin = key})
    local response
    local http = require 'luci.http'
    package.loaded['luci.http'] = {
        getenv = function(name)
            if name == 'REQUEST_METHOD' then return 'POST' end
            if name == 'CONTENT_TYPE' then return 'application/json' end
            return http.getenv(name)
        end,
        content = function() return json.parse(body), #body end,
        prepare_content = function(kind) assert(kind == 'application/json') end,
        write_json = function(result) response = result end,
    }
    controller.plugin_control()
    package.loaded['luci.http'] = http
    return response
end
nixio.setenv('USER', 'u10001'); nixio.setenv('MIUID', '10001'); nixio.setenv('DEV_TYPE', '1')
local list = plugins.plugin_list(nil, true, nil)
assert(list.code == 0 and list.data.pluginhub and list.data.xmhubdockerctl and list.data.official)
assert(list.data.pluginhub.frontend.url == 'https://localhost:443/plugin/10001/pluginhub/index.html#/')
assert(list.data.xmhubdockerctl.frontend.url == 'https://localhost:443/plugin/10001/xmhubdockerctl/index.html#/')
assert(list.data.pluginhub.removable == false and list.data.xmhubdockerctl.removable == false)
local sys_only = plugins.plugin_list(true, nil, nil)
assert(sys_only.data.pluginhub == nil and sys_only.data.xmhubdockerctl == nil)
local uninstalled_only = plugins.plugin_list(nil, false, nil)
assert(uninstalled_only.data.pluginhub == nil and uninstalled_only.data.xmhubdockerctl == nil)
local before = calls
local detail = plugins.plugin_control('info', 'pluginhub')
assert(detail.code == 0 and detail.data.info.plugin == 'pluginhub' and calls == before)
assert(detail.data.frontend.url == list.data.pluginhub.frontend.url)
local proj_detail = plugins.plugin_control('info', 'xmhubdockerctl')
assert(proj_detail.code == 0 and proj_detail.data.info.plugin == 'xmhubdockerctl' and calls == before)
assert(proj_detail.data.frontend.url == list.data.xmhubdockerctl.frontend.url)
assert(plugins.plugin_control('uninstall', 'pluginhub').code == 2102 and calls == before)
assert(plugins.plugin_control('uninstall', 'xmhubdockerctl').code == 2102 and calls == before)
local apps = plugins._get_plugin_list()
local found_hub, found_proj = false, false
for _, app in ipairs(apps) do
    if app.plugin == 'pluginhub' then found_hub = app.installed and not app.removable end
    if app.plugin == 'xmhubdockerctl' then found_proj = app.installed and not app.removable end
end
assert(found_hub and found_proj)
for _, dev in ipairs({'2', '3', '4'}) do
    nixio.setenv('DEV_TYPE', dev)
    local desktop_hub, desktop_proj = 0, 0
    for _, app in ipairs(plugins._get_plugin_list()) do
        if app.plugin == 'pluginhub' and not app.removable then desktop_hub = desktop_hub + 1 end
        if app.plugin == 'xmhubdockerctl' and not app.removable then desktop_proj = desktop_proj + 1 end
    end
    local market = plugins.plugin_list(false, nil, nil)
    -- The Windows market labels a card from the list, then checks HTTP info before opening it.
    for key, projection in pairs(projections) do
        local info = desktop_info(key)
        assert(info.code == 0 and info.data and info.data.install == true, 'market cannot open ' .. key)
        assert(info.data.upgrade == false and info.data.status == 'running')
        assert(info.data.info.id == projection.info.id and info.data.info.plugin == key)
        assert(info.data.frontend.url == market.data[key].frontend.url)
    end
    if market.data.pluginhub.install then desktop_hub = desktop_hub + 1 end
    if market.data.xmhubdockerctl.install then desktop_proj = desktop_proj + 1 end
    assert(desktop_hub == 1 and desktop_proj == 1, 'desktop app and plugin feeds must render one Hub and one projected app')
    assert(market.data.pluginhub.removable == false and market.data.xmhubdockerctl.removable == false)
    assert(plugins.plugin_control('uninstall', 'pluginhub').code == 2102)
    assert(plugins.plugin_control('uninstall', 'xmhubdockerctl').code == 2102)
end
nixio.setenv('USER', 'u10002'); nixio.setenv('MIUID', '10002')
local other_list = plugins.plugin_list(nil, nil, nil)
assert(other_list.data.pluginhub == nil and other_list.data.xmhubdockerctl == nil)
assert(plugins.plugin_control('info', 'pluginhub').code == 2100)
assert(plugins.plugin_control('info', 'xmhubdockerctl').code == 2100)
before = calls
plugins.plugin_control('update')
assert(calls == before + 1)
print('PASS: firmware lists, detail, app navigation, filters, account isolation, official update delegation')
