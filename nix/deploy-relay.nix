{ pkgs, tabernetes }:
let
  bundle = pkgs.runCommand "relay-bundle" { } ''
    mkdir -p "$out"
    cp ${tabernetes}/bin/tabernetes "$out/tabernetes"
    cp ${../deploy/tabernetes-relay.service} "$out/tabernetes-relay.service"
  '';
in
pkgs.writeShellApplication {
  name = "deploy-relay";
  runtimeInputs = [
    pkgs.openssh
    pkgs.gnutar
  ];
  text = ''
    if [ "$#" -ne 1 ]; then
      echo "usage: deploy <ssh host> (for Kubernetes use deploy-cluster)" >&2
      exit 2
    fi
    tar -C ${bundle} -cf - tabernetes tabernetes-relay.service |
      ssh -T -- "$1" 'sudo -n sh -ec "
        cd /opt
        mkdir -p tabernetes-relay
        cd tabernetes-relay
        mkdir -p incoming
        tar --no-same-owner -C incoming -xf -
        mv -f incoming/tabernetes incoming/tabernetes-relay.service .
        install -m 0644 tabernetes-relay.service /etc/systemd/system/
        systemctl daemon-reload
        systemctl enable tabernetes-relay.service
        systemctl restart tabernetes-relay.service
        curl --retry 5 --retry-connrefused --max-time 3 -fsS http://127.0.0.1:8080/api/notes >/dev/null
        systemctl is-active tabernetes-relay.service
      "'
  '';
}
