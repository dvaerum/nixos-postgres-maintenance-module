# Points the fixed GC root at the package that is running the cluster, so the
# package survives garbage collection until the next major upgrade needs it
# (docs/decisions/0012). Re-pointing the same link releases the previous
# package, so exactly one root ever exists.
mkdir -p "$(dirname "$GCROOT_LINK")"
if ! ln -sfn "$PACKAGE" "$GCROOT_LINK"; then
  echo "could not protect $PACKAGE from garbage collection: failed to create $GCROOT_LINK." \
    "If the old generation is garbage-collected before the next major upgrade," \
    "set upgrade.oldPackage explicitly." >&2
  exit 1
fi
echo "protected $PACKAGE from garbage collection via GC root $GCROOT_LINK"
