# Hospital workspace boundaries

A workspace gives a hospital its own staff roster, clinical access, and photo storage connection. A doctor can belong to several hospitals. Their role is evaluated in the context of the selected hospital, so an administrative role at one hospital grants no administrative rights at another.

Clinical work and administration use separate permissions. An assistant can document a visit for an eligible treating doctor. The selected treating doctor determines whose clinical history the visit joins. Treatment sites are available independently of the doctor and can be used to filter visits. The ability to submit a visit leaves the assistant's review permissions unchanged. A doctor can review assigned visits and visits explicitly shared with them. Hospital administrators with hospital-wide review permission can use the clinical dashboard to review across doctors.

![Clinical workflow from Google sign-in and patient consent to photo capture, same-day retakes, and authorized review](../_assets/clinical-workflow.svg)

Sharing gives a colleague access to specific visits, with an expiry date. When the treating doctor shares all current visits, the app grants access to the visits under that doctor's care at that moment. Later visits require their own grant. The app checks access again when someone opens a record, thumbnail, or full photograph.

Platform administration is a separate authorized role. Hospital administrators manage their own hospital workspace, and clinical access follows the selected hospital and membership permissions. A closed workspace retains its patient records and photographs for authorized retention.

See [roles and permissions](../reference/roles.md) for the actions available to each role.
