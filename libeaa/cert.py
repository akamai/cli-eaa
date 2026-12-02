# Copyright 2025 Akamai Technologies, Inc. All Rights Reserved
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from enum import Enum
import logging
import json
import time

from cryptography import x509
from cryptography.hazmat.backends import default_backend

from common import cli, BaseAPI, EAAItem, config
from application import ApplicationAPI
from idp import IdentityProviderAPI

IDP_APP_GAP = 600  # seconds


class CertificateAPI(BaseAPI):
    """
    Manage EAA certificates
    Example of command using this class:
    - Rotate a certificate
      akamai eaa cert crt:/123456 rotate --cert mycert.pem --key mycert.key
    """

    class Type(Enum):
        Custom = 1
        UNK = 2
        SelfSigned = 5
        CertificateAuthority = 6

    class DeployStatus(Enum):
        InProgress = 1
        Completed = 2
        Failed = 3

    def __init__(self, config):
        super(CertificateAPI, self).__init__(config, api=BaseAPI.API_Version.OpenAPI)

    def cert_hosts(self, cert):
        "Extract CN and SAN hostname from certificate."
        hosts = []
        loaded_cert = x509.load_pem_x509_certificate(str.encode(cert), default_backend())
        common_name = loaded_cert.subject.get_attributes_for_oid(x509.oid.NameOID.COMMON_NAME)
        hosts.extend(v.value for v in common_name)
        try:
            san = loaded_cert.extensions.get_extension_for_class(x509.SubjectAlternativeName)
            san_dns_names = san.value.get_values_for_type(x509.DNSName)
            hosts.extend(san_dns_names)
        except x509.ExtensionNotFound:
            pass  # SAN is optional
        return hosts

    def list(self):
        url_params = {'expand': 'true', 'limit': 0}
        data = self.get('mgmt-pop/certificates', params=url_params)
        certificates = data.json()
        total_cert = 0
        logging.info(json.dumps(data.json(), indent=4))
        cli.print('#Certificate-ID,cn,type,expiration,days left,hosts')
        format_line = "{scheme}{uuid},{cn},{cert_type},{expiration},{days_left},{hosts}"
        for total_cert, c in enumerate(certificates.get('objects', {}), start=1):
            cli.print(format_line.format(
                scheme=EAAItem.Type.Certificate.scheme,
                uuid=c.get('uuid_url'),
                cn=c.get('cn'),
                cert_type=CertificateAPI.Type(c.get('cert_type')).name,
                expiration=c.get('expired_at'),
                days_left=c.get('days_left'),
                hosts='+'.join(self.cert_hosts(c.get('cert')))
            ))
        cli.footer("Total %s certificate(s)" % total_cert)

    def rotate(self):
        """
        Update an existing certificate.
        """
        cert_moniker = EAAItem(self._config.certificate_id)
        cli.print("Rotating certificate %s..." % cert_moniker.uuid)
        api_url = 'mgmt-pop/certificates/{certificate_id}'.format(certificate_id=cert_moniker.uuid)

        get_resp = self.get(api_url)
        current_cert = get_resp.json()
        # cli.print(json.dumps(current_cert, sort_keys=True, indent=4))

        payload = {}
        payload['name'] = current_cert.get('name')
        cli.print("Certificate CN: %s (%s)" % (current_cert.get('cn'), payload['name']))
        payload['cert_type'] = current_cert.get('cert_type')
        with self._config.cert as f:
            payload['cert'] = f.read()
        with self._config.key as f:
            payload['private_key'] = f.read()
        if self._config.passphrase:
            payload['password'] = self._config.passphrase
        put_resp = self.put(api_url, json=payload, params={'expand': 'true', 'limit': 0})
        if put_resp.status_code == 200:
            new_cert = put_resp.json()
            # With independent certificate deployment enabled, Custom certificates are deployed on their own
            # and the App/IdP are not marked ready for deployment
            cli.footer("Certificate %s updated, used by %s application/IdP(s)." %
                       (cert_moniker.uuid, new_cert.get('app_count')))
            if self._config.deployafter:
                self.deployafter(cert_moniker.uuid, payload['cert_type'])
            else:
                cli.footer("Please deploy the certificate or the application/IdP(s) at your convenience.")
        else:
            cli.print_error("Error rotating certificate, see response below:")
            cli.print_error(put_resp.text)
            cli.exit(2)

    def status(self):
        """
        Display status for a particular certificate.
        """
        cert_moniker = EAAItem(self._config.certificate_id)
        deploy_status = self.deploystatus(cert_moniker.uuid)
        if deploy_status:
            cli.header("#Certificate POP,status")
            for pop in deploy_status:
                try:
                    pop_status = CertificateAPI.DeployStatus(pop.get('status')).name
                except ValueError:
                    pop_status = pop.get('status')
                cli.print("%s,%s" % (pop.get('pop_name'), pop_status))
        cli.header("#App/IdP ID,name,status")
        app_api = ApplicationAPI(config)
        for app_id, app_name in self.findappsbycert(cert_moniker.uuid):
            # We don't need much info so expand=False to keep it quick
            app_config = app_api.load(app_id, expand=False)
#            cli.print(app_config)
            app_status = ApplicationAPI.Status(app_config.get('app_status'))
            cli.print("%s,%s,%s" % (app_id, app_name, app_status.name))

        idp_api = IdentityProviderAPI(config)
        for idp_id, idp_name in self.findidpbycert(cert_moniker.uuid):
            idp_config = idp_api.load(idp_id)
            idp_status = ApplicationAPI.Status(idp_config.get('idp_status'))
            cli.print("%s,%s,%s" % (idp_id, idp_name, idp_status.name))

    def findappsbycert(self, certid):
        """Find application using certificate identified by `certid`"""
        url_params = {'limit': 10000}
        search_app = self.get('mgmt-pop/apps', params=url_params)
        apps = search_app.json()
        for a in apps.get('objects', []):
            if a.get('cert') == certid:
                yield (EAAItem("app://%s" % a.get('uuid_url')), a.get('name'))

    def findidpbycert(self, certid):
        """Find IdP using certificate identified by `certid`"""
        url_params = {'limit': 10000}
        search_idp = self.get('mgmt-pop/idp', params=url_params)
        idps = search_idp.json()
        for i in idps.get('objects', []):
            if i.get('cert') == certid:
                yield (EAAItem("idp://%s" % i.get('uuid_url')), i.get('name'))

    def deploy(self):
        """
        Deploy a Custom certificate, only for tenants with independent certificate deployment enabled.
        """
        cert_moniker = EAAItem(self._config.certificate_id)
        get_resp = self.get('mgmt-pop/certificates/{certificate_id}'.format(certificate_id=cert_moniker.uuid))
        if get_resp.status_code != 200:
            cli.print_error("Certificate %s not found." % cert_moniker.uuid)
            cli.exit(2)
        cert_type = get_resp.json().get('cert_type')
        if cert_type != CertificateAPI.Type.Custom.value:
            cli.print_error("Only Custom certificates can be deployed on their own. "
                            "Deploy the applications and IdPs using the certificate instead.")
            cli.exit(2)
        if not self.deploycert(cert_moniker.uuid):
            cli.print_error("Independent certificate deployment not available: "
                            "this tenant requires a configuration that can be enabled by Akamai Support. "
                            "Deploy the applications and IdPs using the certificate instead.")
            cli.exit(2)

    def deploycert(self, certid):
        """
        Trigger the independent certificate deployment.
        Return False if independent certificate deployment is not enabled for the tenant
        or the API does not support independent certificate deployment.
        """
        deploy_resp = self.post('mgmt-pop/certificates/{certificate_id}/deploy'.format(certificate_id=certid),
                                json={})
        if deploy_resp.status_code == 403 and "is not enabled for tenant" in deploy_resp.text:
            return False
        if deploy_resp.status_code == 404:
            return False
        if deploy_resp.status_code != 200:
            cli.print_error("Error deploying certificate %s, see response below:" % certid)
            cli.print_error(deploy_resp.text)
            cli.exit(2)
        cli.print("Certificate %s deployment in progress." % certid)
        cli.print("Use 'akamai eaa cert crt://%s status' to monitor the progress." % certid)
        return True

    def deploystatus(self, certid):
        """
        Per-POP deployment status of the certificate.
        Return an empty list if the certificate is not found.
        """
        page_size = 1000  # API max_limit for certificates
        offset = 0
        total_count = None
        while total_count is None or offset < total_count:
            resp = self.get('mgmt-pop/certificates/thin', params={'limit': page_size, 'offset': offset})
            if resp.status_code != 200:
                return []
            resj = resp.json()
            objects = resj.get('objects', [])
            if total_count is None:
                total_count = resj.get('meta', {}).get('total_count', 0)
            for c in objects:
                if c.get('uuid_url') == certid:
                    return c.get('deploy_status', [])
            offset += len(objects)
            if not objects:
                break
        return []

    def deployafter(self, certid, cert_type):
        """
        Trigger deployment of the certificate if independent certificate deployment is enabled,
        otherwise deployment request of all IdP then Apps using the certificate.
        """
        # Only Custom certificates are deployed on their own, other types still need App/IdP deployment
        if cert_type == CertificateAPI.Type.Custom.value and self.deploycert(certid):
            return
        idp_api = IdentityProviderAPI(config)
        idps = list(self.findidpbycert(certid))
        for idp_id, idp_name in idps:
            cli.print("Deploying IdP %s (%s)..." % (idp_name, idp_id))
            idp_api.deploy(idp_id)
        if idps:
            # EAA rejects app deployment while IdP deployment is in progress
            cli.print("Waiting %d seconds for IdP deployment before deploying applications..." % IDP_APP_GAP)
            time.sleep(IDP_APP_GAP)
        app_api = ApplicationAPI(config)
        for app_id, app_name in self.findappsbycert(certid):
            cli.print("Deploying application %s (%s)..." % (app_name, app_id))
            app_api.deploy(app_id)
        cli.print("Deployment(s) in progress, it typically take 3 to 5 minutes")
        cli.print("Use 'akamai eaa cert crt://%s status' to monitor the progress." % certid)

    def delete(self):
        raise NotImplementedError("deletion not implemented")
        pass
