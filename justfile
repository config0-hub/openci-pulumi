default:
    @just --list

# Build and deploy the hosted controller from HEAD.
install:
    @python3 scripts/controller.py install

# Check stack outputs and all deployed Lambda packages.
verify:
    @python3 scripts/controller.py verify

# Remove the confirmed controller stack after draining runs.
uninstall:
    @python3 scripts/controller.py uninstall

# Confirm the selected stack is absent.
verify-clean:
    @python3 scripts/controller.py verify-clean

# Browse the hosted registry without changing it.
console:
    @openci-pulumi console
