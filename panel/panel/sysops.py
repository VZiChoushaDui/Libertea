import os
import shutil
import time
import traceback
import pymongo
import threading
from . import config
from . import settings
from .acl_files import camouflage_host_and_port, list_entry, publish_lists

def run_command(command):
    # go to root directory
    os.chdir(config.get_root_dir())
    # run the command, and return the exit code
    result = os.system(command)

    print("Ran command '" + command + "' and got exit code " + str(result))
    return result

def ___haproxy_reload_internal(sleep_secs):
    print("**** Reloading haproxy container ****")
    if run_command('sleep ' + str(sleep_secs) + ' && docker kill -s HUP ' + config.HAPROXY_CONTAINER_NAME) == 0:
        return True
    
    return False

def haproxy_reload(sleep_secs=2):
    th = threading.Thread(target=___haproxy_reload_internal, args=(sleep_secs,))
    th.start()
    return True
    
def regenerate_camouflage_cert():
    if settings.get_camouflage_domain_without_protocol() is None:
        return False
    
    if run_command('./haproxy/cert-camouflage.sh ' + settings.get_camouflage_domain_without_protocol()) == 0:
        haproxy_reload()
        return True
    
    haproxy_reload()
    return False

def haproxy_renew_certs():
    if run_command('./haproxy/certbot.sh') == 0:
        return True
    
    return False

def haproxy_lists_dir():
    return config.get_root_dir() + 'data/haproxy-lists'

def haproxy_ensure_folder():
    folder = haproxy_lists_dir()
    if not os.path.exists(folder):
        try:
            os.makedirs(folder)
        except:
            pass

def publish_connection_policy(db=None):
    """Refresh the admission snapshot. Failure must not disturb live users."""
    try:
        from .connection_policy import publish
        if db is None:
            db = config.get_mongo_client()[config.MONGODB_DB_NAME]
        publish(db, haproxy_lists_dir() + '/connection-policy.v1')
        return True
    except Exception:
        traceback.print_exc()
        return False

def _publish_haproxy_lists(build):
    changed = publish_lists(haproxy_lists_dir(), build)
    if changed:
        return haproxy_reload()
    return True

def haproxy_update_users_list():
    def build():
        db = config.get_mongo_client()[config.MONGODB_DB_NAME]
        user_lines = []
        panel_lines = []
        user_count = 0
        for user in db.users.find():
            conn = list_entry(user.get('connect_url'))
            panel_id = list_entry(user.get('_id'))
            if conn:
                user_lines.append('/' + conn + '/\n')
                user_lines.append('/' + conn + '___\n')
                user_count += 1
            if panel_id:
                panel_lines.append('/' + panel_id + '/\n')
        for key in (config.get_proxy_connect_uuid(), config.get_proxy_configuration_uuid()):
            token = list_entry(key)
            if token:
                panel_lines.append('/' + token + '/\n')
        print("Wrote " + str(user_count) + " users to haproxy-lists/valid-user-endpoints.lst")
        print("Wrote " + str(len(panel_lines)) + " users to haproxy-lists/valid-panel-endpoints.lst")
        return {
            'valid-user-endpoints.lst': ''.join(user_lines),
            'valid-panel-endpoints.lst': ''.join(panel_lines),
        }
    publish_connection_policy()
    return _publish_haproxy_lists(build)

def haproxy_update_domains_list():
    def build():
        db = config.get_mongo_client()[config.MONGODB_DB_NAME]
        lines = []
        for domain in db.domains.find():
            token = list_entry(domain.get('_id'))
            if token:
                lines.append(token + '\n')
        print("Wrote " + str(len(lines)) + " domains to haproxy-lists/domains.lst")
        return {'domains.lst': ''.join(lines)}
    return _publish_haproxy_lists(build)

def haproxy_update_camouflage_list():
    def build():
        domain = settings.get_camouflage_domain()
        host, port = camouflage_host_and_port(domain)
        print("Wrote " + host + " to haproxy-lists/camouflage-hosts.lst")
        print("Wrote " + str(port) + " to haproxy-lists/camouflage-port.lst")
        return {
            'camouflage-hosts.lst': host + '\n',
            'camouflage-port.lst': str(port) + '\n',
        }
    # Reload even when the hostname file is unchanged so a new DNS answer is picked up.
    publish_lists(haproxy_lists_dir(), build)
    return haproxy_reload()

def haproxy_update_cgnat_enabled_flag():
    def build():
        enabled = settings.get_cgnat_bucketing_enabled()
        print("Wrote cgnat bucketing enabled=" + str(enabled) + " to haproxy-lists/cgnat-enabled.lst")
        return {'cgnat-enabled.lst': ('1' if enabled else '0') + '\n'}
    return _publish_haproxy_lists(build)

SINGBOX_SERVICE = 'libertea-outbound-direct.service'

def apply_outbound_config_later(sleep_secs=2, on_failure=None, on_success=None):
    """Run apply_outbound_config() after sleep_secs.

    Used so the HTTP response (the "applying changes" page) can reach the
    browser before sing-box/HAProxy bounce the tunnel the admin is using.
    """
    def _run():
        time.sleep(sleep_secs)
        success, err = apply_outbound_config()
        callback = on_success if success else on_failure
        if callback is not None:
            try:
                callback() if success else callback(err)
            except Exception as e:
                print('apply_outbound_config_later callback failed:', e)

    th = threading.Thread(target=_run)
    th.start()
    return True

def apply_outbound_config():
    """
    Write new sing-box config from MongoDB, restart the service.
    Reverts to the previous config and restarts if the service fails to start.
    Returns (success: bool, error_msg: str|None).
    """
    from . import outbounds as ob_module

    outbound_json = config.get_root_dir() + 'data/outbound.json'
    outbound_json_bak = outbound_json + '.bak'

    all_obs = ob_module.get_all()

    # Bring up / tear down OpenVPN tunnels first — sing-box needs the
    # tun interfaces to exist before it can bind to them.
    ovpn_ok, ovpn_err = ob_module.apply_openvpn(all_obs)
    if not ovpn_ok:
        return False, ovpn_err

    if os.path.exists(outbound_json):
        shutil.copy2(outbound_json, outbound_json_bak)

    try:
        ob_module.write_config(all_obs)
    except Exception as e:
        return False, f'Failed to write config: {e}'

    os.system(f'systemctl restart {SINGBOX_SERVICE}')
    time.sleep(3)

    if os.system(f'systemctl is-active --quiet {SINGBOX_SERVICE}') == 0:
        haproxy_reload(5)
        return True, None

    error = 'sing-box failed to start with the new config. Reverted to previous config.'
    if os.path.exists(outbound_json_bak):
        shutil.copy2(outbound_json_bak, outbound_json)
        os.remove(outbound_json_bak)
        os.system(f'systemctl restart {SINGBOX_SERVICE}')
        haproxy_reload(5)
    return False, error

def add_ssh_key(ssh_key):
    ssh_keys_dir = '/home/libertea/.ssh'
    ssh_key_file = ssh_keys_dir + '/authorized_keys'

    if not os.path.exists(ssh_keys_dir):
        os.makedirs(ssh_keys_dir)

    if not os.path.exists(ssh_key_file):
        with open(ssh_key_file, 'w') as f:
            f.write(ssh_key + '\n')
        return True

    # check if the key already exists
    with open(ssh_key_file, 'r') as f:
        for line in f.readlines():
            if ssh_key in line:
                return True
            
    # append the key to the file
    with open(ssh_key_file, 'a') as f:
        f.write(ssh_key + '\n')

    return True
