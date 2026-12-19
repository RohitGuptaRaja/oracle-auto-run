import os
import time
import oci

# Config load karo aur key file Linux path par set karo
config_path = os.path.expanduser("~/.oci/config")
config = oci.config.from_file(config_path)
config["key_file"] = os.path.expanduser("~/.oci/key.pem")

tenancy_id = config["tenancy"]

compute_client = oci.core.ComputeClient(config)
identity_client = oci.identity.IdentityClient(config)
vcn_client = oci.core.VirtualNetworkClient(config)

print("Oracle Cloud se connect ho rahe hain...")

# 1. Availability Domains detect karna
ad_list = identity_client.list_availability_domains(tenancy_id).data
ad_names = [ad.name for ad in ad_list]
print(f"Total {len(ad_names)} Availability Domains mile: {ad_names}")

# 2. Subnet detect karna
subnets = vcn_client.list_subnets(tenancy_id).data
if not subnets:
    raise Exception("Koi Subnet nahi mila! Pehle Oracle Console me Default VCN create karein.")
subnet_id = subnets[0].id
print(f"Using Subnet: {subnet_id}")

# 3. Ubuntu ARM Image detect karna
images = compute_client.list_images(
    compartment_id=tenancy_id,
    shape="VM.Standard.A1.Flex",
    operating_system="Canonical Ubuntu",
    sort_by="TIMECREATED",
    sort_order="DESC"
).data

if not images:
    raise Exception("Ubuntu ARM image nahi mili!")
image_id = images[0].id
print(f"Using Image: {images[0].display_name}")

ssh_key = os.environ.get("SSH_PUBLIC_KEY", "").strip()

# 5.5 hours duration (har 100 sec me 1 attempt)
max_duration = int(5.5 * 3600)
start_time = time.time()

attempt = 1
success = False

print("\n🚀 Starting Poller: 2 OCPU, 12 GB RAM | Har 100 seconds me 1 attempt...\n")

while time.time() - start_time < max_duration:
    for ad_name in ad_names:
        current_clock = time.strftime('%X')
        print(f"[{current_clock}] Attempt #{attempt} on {ad_name}...")

        launch_details = oci.core.models.LaunchInstanceDetails(
            compartment_id=tenancy_id,
            availability_domain=ad_name,
            shape="VM.Standard.A1.Flex",
            shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(
                ocpus=2,
                memory_in_gbs=12
            ),
            source_details=oci.core.models.InstanceSourceViaImageDetails(
                image_id=image_id
            ),
            create_vnic_details=oci.core.models.CreateVnicDetails(
                subnet_id=subnet_id,
                assign_public_ip=True
            ),
            display_name="free-arm-server",
            metadata={
                "ssh_authorized_keys": ssh_key
            }
        )

        try:
            res = compute_client.launch_instance(launch_details)
            print("\n" + "="*50)
            print("🎉 BINGO! Server successfully ban gaya!")
            print(f"Instance ID: {res.data.id}")
            print("="*50)
            success = True
            break
        except oci.exceptions.ServiceError as e:
            if "Out of host capacity" in str(e.message) or e.status == 500:
                print(f"  ❌ Out of host capacity ({ad_name})")
            elif "TooManyRequests" in str(e.code) or e.status == 429:
                print(f"  ⚠️ Rate limit hit, extra wait...")
                time.sleep(30)
            else:
                print(f"  ⚠️ Response: {e.message}")

        attempt += 1

        print("  ⏳ Waiting 100 seconds for next attempt...\n")
        time.sleep(100)

    if success:
        break

if not success:
    print("5.5 hours cycle complete. Agla scheduled run fir shuru karega.")
