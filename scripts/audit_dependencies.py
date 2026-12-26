"""Keep the full dependency audit, with one temporary, mitigated exception."""
import json
import subprocess
import sys


def main():
    audit = subprocess.run(
        [sys.executable, '-m', 'pip_audit', '-r', 'requirements.lock', '--format', 'json'],
        stdout=subprocess.PIPE, check=False,
    )
    if audit.returncode != 1:
        return audit.returncode

    report = json.loads(audit.stdout)
    findings = [(package, vulnerability) for package in report['dependencies']
                for vulnerability in package['vulns']]
    for package, vulnerability in findings:
        print(package['name'], package['version'], vulnerability['id'])
    if len(findings) != 1:
        return 1
    package, vulnerability = findings[0]
    if (package['name'].lower() != 'pillow' or package['version'] != '13.0.0'
            or vulnerability['id'] != 'CVE-2026-137940' or vulnerability['fix_versions']):
        return 1

    # Exercise the deployed settings in a fresh process before allowing the exception.
    subprocess.run([sys.executable, 'manage.py', 'test',
                    'patientrecords.tests.ImageMathIsolationTests', '--noinput'], check=True)
    print('Temporary exception for CVE-2026-137940 only. ImageMath imports blocked.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
