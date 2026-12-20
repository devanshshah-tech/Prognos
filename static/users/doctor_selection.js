const doctorSelection = document.getElementById("id_treating_doctor");
const visitDetails = document.getElementById("visit-details");

function showVisitDetailsForSelectedDoctor() {
    visitDetails.hidden = doctorSelection.required && doctorSelection.value === "";
}

if (doctorSelection && visitDetails) {
    doctorSelection.addEventListener("change", showVisitDetailsForSelectedDoctor);
    showVisitDetailsForSelectedDoctor();
}
