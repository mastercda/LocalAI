// SPDX-License-Identifier: MIT
package gallery_test

import (
	"context"
	"os"
	"path/filepath"

	"github.com/mudler/LocalAI/core/config"
	"github.com/mudler/LocalAI/core/gallery"
	"github.com/mudler/LocalAI/pkg/system"
	. "github.com/onsi/ginkgo/v2"
	. "github.com/onsi/gomega"
	"gopkg.in/yaml.v3"
)

var _ = Describe("NeuTTS gallery entries", func() {
	DescribeTable("install a discoverable TTS config without a missing local model file",
		func(name, engine, modelID string) {
			entries, err := loadGalleryIndex()
			Expect(err).NotTo(HaveOccurred())
			entry, ok := indexEntriesByName(entries)[name]
			Expect(ok).To(BeTrue())
			Expect(entry.GetKnownUsecases()).NotTo(BeNil())
			Expect(*entry.GetKnownUsecases() & config.FLAG_TTS).To(Equal(config.FLAG_TTS))

			dir := GinkgoT().TempDir()
			state, err := system.GetSystemState(system.WithModelPath(dir))
			Expect(err).NotTo(HaveOccurred())
			data, err := yaml.Marshal([]gallery.GalleryModel{entry})
			Expect(err).NotTo(HaveOccurred())
			path := filepath.Join(dir, "gallery.yaml")
			Expect(os.WriteFile(path, data, 0600)).To(Succeed())
			galleries := []config.Gallery{{Name: "neutts-test", URL: "file://" + path}}
			err = gallery.InstallModelFromGallery(context.Background(), galleries, nil, state, nil,
				name, entry, func(string, string, string, float64) {}, false, false, false)
			Expect(err).NotTo(HaveOccurred())

			data, err = os.ReadFile(filepath.Join(dir, name+".yaml"))
			Expect(err).NotTo(HaveOccurred())
			var installed config.ModelConfig
			Expect(yaml.Unmarshal(data, &installed)).To(Succeed())
			Expect(installed.Backend).To(Equal("neutts"))
			Expect(installed.Model).To(BeEmpty())
			Expect(installed.HasUsecases(config.FLAG_TTS)).To(BeTrue())
			Expect(installed.Options).To(ContainElement("engine:" + engine))
			Expect(installed.Options).To(ContainElement("model_id:" + modelID))
			idx, err := gallery.BuildStorageIndex(state)
			Expect(err).NotTo(HaveOccurred())
			for _, model := range idx.Models {
				if model.Name == name {
					Expect(model.Missing).To(BeEmpty())
					return
				}
			}
			Fail("installed NeuTTS model missing from storage index")
		},
		Entry("neutts-mini-1", "neutts-mini-1", "mini", "neuphonic/neutts-mini-1"),
		Entry("neutts-2e", "neutts-2e", "2e", "neuphonic/neutts-2e"),
	)
})
