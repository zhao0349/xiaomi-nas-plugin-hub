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
local active_projections = {}
io.open = function(path, mode)
    local value
    if path == '/data/plugin/plugin-hub/native-access.json' then value = access end
    if path == '/data/plugin/plugin-hub/native-entry.json' then value = descriptor end
    if path == '/data/plugin/plugin-hub/native-projections.json' then value = active_projections end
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
local plugins = require 'luci.function.NasPluginCenter'
local controller = require 'luci.module.plugincenter'
local function request(route, input)
    nixio.setenv('PATH_INFO', '/plugincenter/' .. route)
    local body = json.stringify(input)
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
    controller[route]()
    package.loaded['luci.http'] = http
    return response
end
local function desktop_info(key)
    return request('plugin_control', {control = 'info', plugin = key})
end
local function app_in(list, key)
    local found
    for _, app in ipairs(list) do
        if app.plugin == key then
            assert(not found, 'duplicate app ' .. key)
            found = app
        end
    end
    return found
end

-- Run two CGI loads in this Lua process. Only the synthetic pin state changes.
local original_wait = common.waitExec
local original_handlers = {}
for k, v in pairs(plugins) do original_handlers[k] = v end
local function load_adapter(pins)
    common.waitExec = original_wait
    for k, v in pairs(original_handlers) do plugins[k] = v end
    active_projections = pins
    dofile(arg[1])
end
local fake_dir = '/test-fixture-user-config'
local load_json = common.loadJson
common.loadJson = function(path)
    if path == fake_dir .. '/app_list' then return {} end
    return load_json(path)
end
package.loaded.uci = {cursor = function()
    return {get = function(_, _, user) return user == 'u10001' and 'admin' or 'user' end}
end}
-- A previously opened, now unpinned app must stay out of history.
local sqlite = require 'lsqlite3'
package.loaded.lsqlite3 = {open = function(path)
    assert(path == fake_dir .. '/.app_history.db')
    local db = sqlite.open_memory()
    assert(db:exec('CREATE TABLE app_history(id, open_time); INSERT INTO app_history VALUES(11102, 1)') == sqlite.OK)
    return db
end}
nixio.setenv('USER_CONFIG_DIR', fake_dir)
nixio.setenv('USER', 'u10001'); nixio.setenv('MIUID', '10001'); nixio.setenv('DEV_TYPE', '2')
load_adapter({})
local key = 'xmhubdockerctl'
local cached_apps = request('get_app_list', {widget_only = false}).data.app
assert(app_in(cached_apps, 'official') and app_in(cached_apps, 'pluginhub'))
local unpinned_market = request('plugin_list', {}).data
for plugin, _ in pairs(projections) do
    local cached = assert(app_in(cached_apps, plugin), 'desktop cache misses ' .. plugin)
    assert(cached.installed == false and cached.removable and cached.type == 'plugin')
    assert(not unpinned_market[plugin])
end
assert(not desktop_info(key).data)
assert(not app_in(request('get_app_list', {widget_only = true}).data.app, key))
assert(not app_in(request('get_open_history', {}).data.app, key))
nixio.setenv('DEV_TYPE', '1')
assert(not app_in(request('get_app_list', {}).data.app, key))
nixio.setenv('DEV_TYPE', '2'); nixio.setenv('USER', 'u10002'); nixio.setenv('MIUID', '10002')
assert(not app_in(request('get_app_list', {}).data.app, key))

load_adapter(projections)
io.open = open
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
assert(detail.data.removable == false)
assert(detail.data.frontend.url == list.data.pluginhub.frontend.url)
local proj_detail = plugins.plugin_control('info', 'xmhubdockerctl')
assert(proj_detail.code == 0 and proj_detail.data.info.plugin == 'xmhubdockerctl' and calls == before)
assert(proj_detail.data.removable == false)
assert(proj_detail.data.frontend.url == list.data.xmhubdockerctl.frontend.url)
assert(plugins.plugin_control('uninstall', 'pluginhub').code == 2102 and calls == before)
assert(plugins.plugin_control('uninstall', 'xmhubdockerctl').code == 2102 and calls == before)
local apps = plugins._get_plugin_list()
local found_hub, found_proj = false, false
for _, app in ipairs(apps) do
    if app.plugin == 'pluginhub' then found_hub = app.installed and app.removable end
    if app.plugin == 'xmhubdockerctl' then found_proj = app.installed and app.removable end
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
    assert(app_in(request('get_app_list', {widget_only = false}).data.app, key).installed)
    -- The Windows market labels a card from the list, then checks HTTP info before opening it.
    for key, projection in pairs(projections) do
        local info = desktop_info(key)
        assert(info.code == 0 and info.data and info.data.install == true, 'market cannot open ' .. key)
        assert(info.data.upgrade == false and info.data.status == 'running')
        assert(info.data.info.id == projection.info.id and info.data.info.plugin == key)
        assert(info.data.frontend.url == market.data[key].frontend.url)
        if key == 'xmhubnvr' then
            assert(info.data.info.id == 11109)
            assert(info.data.frontend.url == 'https://localhost:443/plugin/10001/xmhubnvr/index.html#/')
        end
        local cached = app_in(cached_apps, key)
        assert(cached.id == info.data.info.id and cached.url == info.data.frontend.url,
               'the first icon click must resolve against the pre-pin desktop cache for ' .. key)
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

-- Custom Web App card projection & desktop launcher cache verification (native-read.lua zero-change).
local web_key = 'xmhubweb12001'
local web_launcher = {id = 12001, plugin = web_key, name = 'Portainer', icon = 'webapp-icons/xmhubweb12001.png'}
local web_projection = {
    status = 'running', install = true, enable = true, upgrade = false,
    icon = '/icon/xmhubweb12001.icon?v=1',
    frontend = {
        title = 'Portainer', desc = 'Docker UI', type = 'url', permission = {'admin'},
        dev_type = {1, 2, 3, 4}, url = {{dev_type = {1, 2, 3, 4}, url = '/index.html#/'}},
        sortid = 12001, widget = {},
    },
    info = {
        plugin = web_key, name = 'Portainer', id = 12001, version = '1.0.1',
        tags = {'community', 'webapp'}, desc = 'Docker UI', developer = 'Custom Web App',
        publisher = 'community', system = false, port = '9443', type = 'standard',
        ext = {admin = true, webAppKey = web_key, openMode = 'proxy_direct'},
    },
}
io.open = function(path, mode)
    local value
    if path == '/data/plugin/plugin-hub/native-access.json' then value = access end
    if path == '/data/plugin/plugin-hub/native-entry.json' then value = descriptor end
    if path == '/data/plugin/plugin-hub/native-projections.json' then value = active_projections end
    if value then return {read = function() return json.stringify(value) end, close = function() end} end
    return open(path, mode)
end
nixio.setenv('USER', 'u10001'); nixio.setenv('MIUID', '10001'); nixio.setenv('DEV_TYPE', '2')
load_adapter({desktopLaunchers = {web_launcher}})
local web_cached_apps = request('get_app_list', {widget_only = false}).data.app
local web_cached = assert(app_in(web_cached_apps, web_key), 'desktop cache misses ' .. web_key)
assert(web_cached.installed == false and web_cached.removable and web_cached.type == 'plugin')
assert(not request('plugin_list', {}).data[web_key])
assert(not desktop_info(web_key).data)

load_adapter({xmhubweb12001 = web_projection, desktopLaunchers = {web_launcher}})
io.open = open
nixio.setenv('USER', 'u10001'); nixio.setenv('MIUID', '10001'); nixio.setenv('DEV_TYPE', '1')
local web_mobile_list = plugins.plugin_list(nil, true, nil)
assert(web_mobile_list.data[web_key] and web_mobile_list.data[web_key].removable == false)
assert(web_mobile_list.data[web_key].frontend.url == 'https://localhost:443/plugin/10001/xmhubweb12001/index.html#/')
local web_mobile_apps = plugins._get_plugin_list()
local web_found_mobile = false
for _, app in ipairs(web_mobile_apps) do
    if app.plugin == web_key then web_found_mobile = app.installed and app.removable end
end
assert(web_found_mobile, 'mobile _get_plugin_list must classify custom web app as market plugin (removable=true)')
assert(plugins.plugin_control('info', web_key).data.removable == false)
assert(plugins.plugin_control('uninstall', web_key).code == 2102)

for _, dev in ipairs({'2', '3', '4'}) do
    nixio.setenv('DEV_TYPE', dev)
    local web_desktop_count = 0
    for _, app in ipairs(plugins._get_plugin_list()) do
        if app.plugin == web_key and not app.removable then web_desktop_count = web_desktop_count + 1 end
    end
    local web_market = plugins.plugin_list(false, nil, nil)
    if web_market.data[web_key].install then web_desktop_count = web_desktop_count + 1 end
    assert(web_desktop_count == 1, 'desktop feed must render one deduplicated entry for ' .. web_key)
    local web_info = desktop_info(web_key)
    assert(web_info.code == 0 and web_info.data and web_info.data.info.id == 12001)
    assert(web_cached.id == web_info.data.info.id and web_cached.url == web_info.data.frontend.url)
    assert(plugins.plugin_control('uninstall', web_key).code == 2102)
end

nixio.setenv('USER', 'u10002'); nixio.setenv('MIUID', '10002')
assert(plugins.plugin_list(nil, nil, nil).data[web_key] == nil)
assert(plugins.plugin_control('info', web_key).code == 2100)

print('PASS: firmware lists, pre-pin launch cache, pin visibility, history/widget filters, detail, account isolation and official delegation')
