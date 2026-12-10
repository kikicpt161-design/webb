import os
import zipfile
import shutil

# Jika ada autostore_v5.zip di home/parent, ekstrak ulang dengan bersih ke folder saat ini
for candidate in ["autostore_v5.zip", "../autostore_v5.zip", "../../autostore_v5.zip"]:
    if os.path.exists(candidate):
        with zipfile.ZipFile(candidate, "r") as zf:
            for member in zf.namelist():
                base = os.path.basename(member)
                if base and base != "store.db":
                    with zf.open(member) as src_f, open(base, "wb") as dst_f:
                        shutil.copyfileobj(src_f, dst_f)
        print("Di-restore dari:", candidate)
        break
