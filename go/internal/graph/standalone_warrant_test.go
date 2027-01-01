package graph

import (
	"fmt"
	"strings"
	"testing"
)

// Standalone-claim warrant rule (spec/WARRANT.md, "Standalone claims (no premises)").
// A claim whose justification path holds nothing but itself is self-grounded
// only if provenance.independent is true AND (truth category is
// conservation_law or mathematical_identity, OR at least one evidence_id
// resolves in storage). Otherwise unwarranted, with an assumption that names
// the claim. Declaring independence is not evidence.

var standaloneCategories = []string{
	"physical_observation", "sourced_material_data", "conservation_law",
	"documented_decision", "assumption", "fitted_parameter",
	"model_derived", "validation_result", "mathematical_identity",
}

var selfGroundedCategories = map[string]bool{
	"conservation_law":      true,
	"mathematical_identity": true,
}

func standaloneExpected(cat string, independent bool, evidenceState string) string {
	resolved := evidenceState == "resolved"
	if independent && (selfGroundedCategories[cat] || resolved) {
		return "warranted"
	}
	return "unwarranted"
}

func TestStandaloneClaimSelfGrounding(t *testing.T) {
	evidenceStates := []string{"none", "dangling", "resolved"}
	for _, cat := range standaloneCategories {
		for _, independent := range []bool{true, false} {
			for _, ev := range evidenceStates {
				t.Run(fmt.Sprintf("%s/independent=%v/%s", cat, independent, ev), func(t *testing.T) {
					object := fmt.Sprintf(
						`{"id":"solo","title":"Standalone claim","truth_category":%q,`+
							`"provenance":{"source":"src","independent":%v}`, cat, independent)
					switch ev {
					case "dangling":
						object += `,"evidence_ids":["ev-missing"]}`
					case "resolved":
						object += `,"evidence_ids":["ev-ok"]}`
					default:
						object += `}`
					}
					snapshot := `{"objects":[` + object + `]`
					if ev == "resolved" {
						snapshot += `,"evidence":[{"id":"ev-ok"}]`
					}
					snapshot += `}`
					g, err := Load(strings.NewReader(snapshot))
					if err != nil {
						t.Fatal(err)
					}
					w := g.CheckWarrant("solo")
					want := standaloneExpected(cat, independent, ev)
					if w.Status != want {
						t.Fatalf("status = %q, want %q: %+v", w.Status, want, w)
					}
					if want == "unwarranted" {
						if len(w.Assumptions) == 0 {
							t.Fatalf("unexplained unwarranted verdict: %+v", w)
						}
						named := false
						for _, a := range w.Assumptions {
							if strings.Contains(a, "solo") {
								named = true
							}
						}
						if !named {
							t.Fatalf("explanation must name the claim: %v", w.Assumptions)
						}
					}
				})
			}
		}
	}
}

func TestStandaloneClaimWithoutProvenance(t *testing.T) {
	g, err := Load(strings.NewReader(`{"objects":[
		{"id":"solo","title":"Standalone claim","truth_category":"model_derived"}
	]}`))
	if err != nil {
		t.Fatal(err)
	}
	w := g.CheckWarrant("solo")
	if w.Status != "unwarranted" {
		t.Fatalf("status = %q, want unwarranted: %+v", w.Status, w)
	}
	if len(w.Assumptions) == 0 {
		t.Fatalf("unexplained unwarranted verdict: %+v", w)
	}
}

func TestPremisedConclusionOnAssumptionStaysConditional(t *testing.T) {
	// The standalone rule must not touch claims with premises: a conclusion
	// that depends on a stated assumption remains conditionally_warranted.
	g, err := Load(strings.NewReader(`{"objects":[
		{"id":"claim","title":"Conclusion","truth_category":"model_derived",
		 "provenance":{"source":"src","independent":true}},
		{"id":"premise","title":"Stated assumption","truth_category":"assumption",
		 "provenance":{"source":"src","independent":false},
		 "relations":[{"to":"claim","type":"supports"}]}
	]}`))
	if err != nil {
		t.Fatal(err)
	}
	w := g.CheckWarrant("claim")
	if w.Status != "conditionally_warranted" {
		t.Fatalf("status = %q, want conditionally_warranted: %+v", w.Status, w)
	}
}

func TestPremisedConclusionWithoutIndependentGroundingStaysUnwarranted(t *testing.T) {
	g, err := Load(strings.NewReader(`{"objects":[
		{"id":"claim","title":"Conclusion","truth_category":"model_derived",
		 "provenance":{"source":"src","independent":true}},
		{"id":"premise","title":"Ungrounded observation","truth_category":"physical_observation",
		 "provenance":{"source":"src","independent":false},
		 "evidence_ids":["ev-missing"],
		 "relations":[{"to":"claim","type":"supports"}]}
	]}`))
	if err != nil {
		t.Fatal(err)
	}
	w := g.CheckWarrant("claim")
	if w.Status != "unwarranted" {
		t.Fatalf("status = %q, want unwarranted: %+v", w.Status, w)
	}
}