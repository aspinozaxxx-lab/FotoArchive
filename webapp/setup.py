"""One-time, interactive provisioning. No password in process arguments or settings."""
import argparse
from datetime import datetime, timezone, timedelta
from getpass import getpass
import ipaddress
import json
import os
import subprocess
from argon2 import PasswordHasher
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from . import CONFIG


def protect(folder):
    folder.mkdir(mode=0o700,parents=True,exist_ok=True)
    if os.name == 'nt':
        sid = subprocess.check_output(['whoami.exe','/user','/fo','csv','/nh']).split(b'","')[-1].strip().strip(b'"').decode('ascii')
        subprocess.run(['icacls.exe',str(folder),'/inheritance:r','/grant:r',
                        f'*{sid}:(OI)(CI)F','*S-1-5-18:(OI)(CI)F'],check=True,stdout=subprocess.DEVNULL)


def configure(folder, host, user, password, renew=False):
    net = ipaddress.IPv4Interface(host)
    if not net.ip.is_private or net.ip.is_loopback or net.network.prefixlen < 16:
        raise ValueError('Укажите частный IPv4-адрес с маской подсети')
    if not user.strip() or len(password)<12:
        raise ValueError('Нужно имя пользователя и пароль длиной от 12 символов')
    protect(folder)
    cfg = dict(host=str(net.ip),network=str(net.network),user=user,
               password_hash=PasswordHasher().hash(password))
    old = folder/'account.json'
    if renew or not old.exists() or json.loads(old.read_text('utf8'))['host']!=cfg['host'] or not all(
            (folder/f).is_file() for f in ('key.pem','server.pem','FotoArchive.cer')):
        key = ec.generate_private_key(ec.SECP256R1())
        subject = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, 'FotoArchive')])
        now = datetime.now(timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject)
            .serial_number(x509.random_serial_number()).public_key(key.public_key())
            .not_valid_before(now-timedelta(minutes=10)).not_valid_after(now+timedelta(days=365))
            .add_extension(x509.BasicConstraints(ca=False,path_length=None),critical=True)
            .add_extension(x509.ExtendedKeyUsage([x509.ExtendedKeyUsageOID.SERVER_AUTH]),critical=False)
            .add_extension(x509.SubjectAlternativeName([x509.DNSName('localhost'),
                x509.IPAddress(net.ip),x509.IPAddress(ipaddress.ip_address('127.0.0.1'))]),critical=False)
            .sign(key,hashes.SHA256()))
        (folder/'key.pem').write_bytes(key.private_bytes(serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,serialization.NoEncryption()))
        (folder/'server.pem').write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        (folder/'FotoArchive.cer').write_bytes(cert.public_bytes(serialization.Encoding.DER))
    temp = old.with_suffix('.tmp')
    temp.write_text(json.dumps(cfg),'utf8')
    temp.replace(old)


if __name__=='__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--host',required=True,help='IPv4/prefix')
    parser.add_argument('--user',required=True)
    parser.add_argument('--renew',action='store_true')
    args = parser.parse_args()
    configure(CONFIG,args.host,args.user,getpass('New password: '),args.renew)
    print(f'HTTPS ready for {args.user} at {args.host.split("/")[0]}:8743')
